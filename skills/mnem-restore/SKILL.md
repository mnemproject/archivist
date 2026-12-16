---
name: mnem-restore
expose: custodian
description: >-
  Bring a decommissioned deployment back from its restore bundle — restart the chain from the archived
  chainspec (same genesis hash) + archive-node DB, re-hydrate the content stores from disk, and verify every
  channel against the chain's root_kuris. Trivial BECAUSE decommission mutated no chain state: restart = the
  full ACTIVE state back, no reactivation. Two modes: read-only historical, or reactivate-to-operating.
  Mode C is the DISASTER runbook: bring a tenant back from only the custodian's recovery words + the tap disks
  (and each series passphrase), with every key opened from the chain's K2 escrow — use it whenever someone
  asks "how do we recover if everything is lost", "restore from the taps", or "what do the recovery words
  recover".
---

# mnem restore

The mirror of decommission: rebuild a deployment from the self-describing bundle it left on disk. Design:
`docs/deployment-lifecycle.md` §5. Because decommission **nulled nothing on-chain**, the archive-node DB is the
full ACTIVE state — so restore is a restart, not a reconstruction.

> **Who runs this:** an operator restoring a deployment (disaster recovery, reactivation, or read-only
> historical access). Chain-side steps DELEGATE to `metarium-chain-operator` / `metarium-chain-deployment`
> (build + run the node); this skill orchestrates + verifies.

**Waking a SLEEPING chain is `mnem-chain-sleep`, not this skill.** A chain put to sleep (docs/chain-sleep-mode.md)
left no restore bundle or archive-node DB here: its chainspec and block ranges live in a project on ANOTHER,
running chain (the host's code book and data book), with a `chain_sleep` record naming the final block F and
its hash. Its WAKE runbook pulls the spec and ranges from those books (`ops/chain-book.py pull-spec` /
`pull-ranges` → `recover-chain.sh --spec … --ranges …`), checks block F's hash, then brings the contents back
from the tap disks — using this skill's step 3 (and Mode C's C5–C6) for that part. Choose ONE source: the
kept node disk or the host books, never both.

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers, when routing is ambiguous (read-only vs
reactivate), or when the user asks what's happening; mark the active phase with `▶`.

```
  ┌────────────────────────────────────┐
  │ 0 · Read restore.json (the bundle) │  genesis · code@commit · DB · channels · key pointers
  └─────────────────┬──────────────────┘
                    ▼
  ┌────────────────────────────────────────────┐
  │ 1 · Chain restart — archived chainspec     │  delegate: metarium-chain-*
  │ VERBATIM + archive-node DB → SAME genesis  │
  │ hash, full ACTIVE state back               │
  └─────────────────┬──────────────────────────┘
     read-only      │      reactivate-to-operating
     historical ────┼────▶ 2 · validator/session keys from custody → chain LIVE
     (skip 2)       ▼
  ┌────────────────────────────────────────────┐
  │ 3 · Re-hydrate stores — preservation.      │
  │ replicate_book, disk → store, per channel  │
  └─────────────────┬──────────────────────────┘
                    ▼
  ┌────────────────────────────────────────────┐
  │ 4 · Verify BOTH — verify_bundle_content=[] │  neither alone suffices
  │ AND verify_fixity intact, per channel      │
  └─────────────────┬──────────────────────────┘
                    ▼
  ┌────────────────────────────────────────────┐
  │ 5 · keyring + index/media serving + status │  no reactivation step —
  │ panel — the deployment is operating        │  nothing was nulled
  └────────────────────────────────────────────┘
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example:

```
Restore "family-archive" · reactivate-to-operating        [3/6]
  ✅ 1  bundle manifest read — genesis + channels indexed
  ✅ 2  node up from archived chainspec — genesis hash matches
  ▶️ 3  validator/session keys restored — awaiting block production…
  ⬜ 4  channels re-hydrated (replicate_book, disk → store)
  ⬜ 5  verify_bundle_content [] + verify_fixity intact per channel
  ⬜ 6  keyring + serving up, status panel regenerated
```

## Read the bundle first
`bootstrap.restore_bundle.read_restore_manifest(<bundle>/restore.json)` → the index: `genesis_hash`, chain
`code`@commit + `spec_version` + `archive_db`, the archived `channels` (`{book_uuid, channel, root_kuri,
disk_path}`), the `key_custody` pointers, and the node topology. The inventory/principal book on disk is the
fuller manifest.

## The flow
1. **Chain back up (delegate).** Fork/clone the chain `code` @ commit + build the node (chain skills). Start a
   node **from the archived chainspec byte-for-byte** + restore the `archive_db` snapshot → **same genesis
   hash, full on-chain state back** (every `PrincipalChannelOf` / channel / ACL / `root_kuri` intact). Never
   regenerate genesis — bookUUIDs (`uuid5(genesis:channel)`), the read-request delegation context, and
   `mnem://` permalinks all bind to `genesis_hash`; a different hash breaks every portable identity.
2. **Consensus (reactivate-to-operating only).** Restore the validator/session keys from their off-system
   custody (the `key_custody` locations) → the validator produces blocks → the chain is LIVE. Skip for a
   **read-only historical** restore (a non-validating node that only answers queries).
3. **Content back.** For each channel, copy in REVERSE (disk → the restored store) with the **preservation**
   `replicate_book` — the inventory-recording one, NOT `stack.replicate_book` — so the re-hydrated copy is
   filed with a `fixity_anchor` that verify can re-derive against:
   ```
   from physical.preservation import replicate_book, verify_fixity
   rep = replicate_book(inventory, source_accession=<the disk archive record>,
                        src_store=<disk LocalDirBackend>, dest_store=<restored store: local or cloud>,
                        dest_storage_kind=<"disk"|"cloud">, signer=<you>,
                        home_book_uuid=<the book's uuid>,                  # CONTENT book → re-hydrate blobs
                        chain=<mnembook client>, channel_id=<the book's channel>,
                        key=<the book's content key>,                      # declared chunked files
                        root_kuri=<the restored chain's custodian_metadata root_kuri>)
   ```
   **`key` is REQUIRED for a book holding files whose records declare a chunked layout**
   (docs/flat-commit-fee-plan.md): only their manifest is on chain, and their chunks are read from the
   declaration with the key. Without it the copy is not called media-verified.
   **`home_book_uuid` is REQUIRED for a content book** (else the re-hydration is structure-only — the media
   never comes back, yet reports complete: the 530 MB → 23 KB trap).
   Then **verify in TWO steps — both required:**
   - **Manifest↔chain agreement (cheap pre-flight):** `bootstrap.restore_bundle.verify_bundle_content(manifest,
     resolve_root=<restored chain's custodian_metadata>)` must return `[]`. This only confirms the restored
     chain's `root_kuri` matches the manifest's recorded one — it does **NOT** re-hash content, so it is NOT
     fixity on its own.
   - **Real content fixity (re-derivation):** `verify_fixity(inventory, rep.accession_number, <restored store>,
     signer=<you>, last_verified=<now>, home_book_uuid=<the book's uuid>)` per channel — with `home_book_uuid`
     this re-derives the sealed `source.ypath` media blobs too and re-hashes them against the `fixity_anchor`
     (== the on-chain `root_kuri`), which is what actually proves the blobs are present + intact (trustless,
     content-addressed). Without it the check is structure-only and a media book with no bytes reads intact.
     `intact=False` = corrupt/incomplete archive; stop + report before serving.
4. **Keys + serving.** Restore the keyring (per-book content keys) from custody → content decryptable. Restart
   the index + media (`ops/start-serving.sh`). Regenerate the operator status panel.
5. **No reactivation step.** Because nothing was nulled, the resolvers/ACLs came back with the DB — the
   deployment is operating again as soon as the validator + services are up. (The old `decommission` /
   `decommissioned` request yObjs are harmless history in the books; leave them, or clear them if resuming.)

## Mode C — from PAPER + TAP DISKS only (everything else is gone)

The disaster case: no cloud project, no Secret Manager, no vault, no restore bundle. What survives is
**(a) the custodian's recovery words** (plus sudo's words where sudo is a separate key, and each validator seed if
K2's escrow predates the loss) and **(b) the tap disks of each series + that series' passphrase**. K2
(docs/k2-keyring-escrow-build-plan.md) is what makes (a)+(b) enough for the keys: every book key is escrowed
on chain under the custodian's principal-book key, and that key is granted to the words.

Status legend, per step — read it before trusting a step:
**PROVEN** = exercised end to end by a test or a live drill · **BUILT** = the tool exists and is tested, but
never run in this order from disks alone · **NOT BUILT** = a gap; do it by hand or stop.

| # | Step | How | Status |
|---|---|---|---|
| C0 | **Open the disks.** Each series has its own passphrase (on paper). Then read `MNEM-VOLUME.json`: it names the chain by GENESIS — refuse a disk whose genesis is not the one on your paper. | `ops/shelf.py open <volume_id> --device <disk>`; the disk's `README.txt`; `docs/chain-tapping-plan.md` §3, §10b | BUILT only where the vault still holds the passphrase (`open_volume` reads it from there). From PAPER on a clean machine: NOT BUILT — unlock by hand as the disk's `README.txt` says |
| C1 | **Words → keys.** `Keypair.create_from_mnemonic(words)` gives the custodian's sr25519 signer (its ss58 must equal the custodian on paper). K1 gives its X25519 enc key: HKDF-SHA256 over the sr25519 mini secret, salt `mnem/identity`, info `mnem/enc-x25519/v1` (`content.keywrap.derive_recipient_keypair`). Never write either to disk; pipe the words on stdin to each tool. | `content.escrow.recovery_keypair_from_seed` | PROVEN (`ops/recovery-drill.py`, tests) |
| C2 | **The node binary.** Build it from the chain's source at the commit its runtime was built from (metarium-chain-deployment). | metarium-chain-deployment | NOT BUILT from the chain itself: the binary in the chain's own code book (audit K5) does not exist yet — today this needs GitHub (or a saved binary) |
| C3 | **Chain back, same genesis.** `recover-chain.sh --ranges <disk>/chain/blocks/ [--ranges <next disk>/chain/blocks/ …]` with `<disk>/chain/chainspec-raw.json` VERBATIM. It refuses a gap, a second genesis, or a bad sha256. Check the head hash against the last range's `.json` `to_hash`. | `skills/metarium-chain-deployment/assets/recover-chain.sh` | BUILT; replay from a TAP never run. Ranges exist only once each archive node's block-export cron is re-installed (audit K5) |
| C4 | **Block production.** A one-validator chain halts without its GRANDPA/AURA keys. Open the escrowed validator seed (C6's output, `secrets[<chain>-validator-N-session]`) and insert it into the node's keystore (metarium-chain-deployment `references/keys-and-genesis.md`); start the validator; confirm it produces AND finalizes H+1. | `ops/recovery-drill.py` opens it | Opening: PROVEN on the double; Portkey live drill pending. Insert + finalize: NOT RUN |
| C5 | **Content back.** Copy each disk's `/store/<bucket>/…` into the new store (it is the GCS object layout byte for byte), then verify each book's tree against its on-chain `root_kuri` (Mode A/B step 3's `verify_fixity` with `home_book_uuid`). | `content.replicate.copy_missing` disk → store; `physical.preservation.verify_fixity` | BUILT; never run from a series |
| C6 | **Every book key + the validator seed, from the chain.** `ops/recovery-drill.py --rpc <restored node> --store <store>` with the words on stdin (NO `--keyring` — none exists after a disaster; the report then says `compared: false`). `<store>` is the restored bucket (`gs://<bucket>/<prefix>`) or a mounted disk's `<disk>/store/<bucket>/<prefix>`. It opens the home grant in the custodian's principal book, then every escrowed key and sealed secret from the anchored root (no index needed), and reports each channel; exit 0 = every channel opens. | `ops/recovery-drill.py`, `content.escrow.open_keyring` | PROVEN on the pallet double (words path and home-key path, with and without a comparison keyring). Portkey: pending L3 |
| C6b | **A fresh keyring from what opened.** Re-run C6 with `--write-keyring <dir>/<deployment>-book-keyring.json`: after a green drill it writes the opened keys to a NEW 0600 keyring (create-only) — then copy it to a second location (≥2 homes). Never printed. | `ops/recovery-drill.py --write-keyring` | PROVEN on the pallet double |
| C7 | **Re-seat a fresh runtime + re-mint the replaceable.** Runtime keys, the relay master + tokens, capability/HLS/device keys, OAuth tokens are all replaceable (audit table): mint new ones, seat the new runtime key as an actant on the books it writes (`stack.add_actant`, configurator-signed), retire the old addresses. Operators: rotate via `ops/rotate-operator.py`. | mnem-archivist-operator, mnem-cloud tenant-installation | NOT RUN as a recovery sequence |
| C8 | **Index back.** The index is a projection: re-project each book from its anchored root (`ops/sync-index-projection.py compute → push`, or the tenant watcher's backfill), then `ops/verify-index-completeness.py`. | `ops/sync-index-projection.py` | BUILT; never run as a whole-tenant rebuild |
| C9 | **Prove it.** The state root at the last range equals the one recorded at tap time; the kuris match; ONE sealed channel decrypts with a C6 key. Only then point the domain at it. | — | NOT RUN (the tenant-a drill, audit P4) |

**Hard rules for Mode C.** Same genesis or stop (Mode A/B's invariant applies). Keys come from the CHAIN
(C6), never from an operator's workspace. The words and passphrases are typed or piped, never written,
never put in argv, never pasted into a transcript. A step marked NOT BUILT is a stop-and-ask, not an
improvisation (see `mnem-operator-recovery`).

**What is still needed before Mode C is fully proven** (from `docs/key-recovery-audit.md` P0–P5): the node
binary + chainspec in the chain's own code/data book (K5), the block-export crons re-installed, the
mnem.com "restore an archive" flow (import a chainspec + blocks without minting a genesis), and the tenant-a
drill run end to end. Update the Status column here as each lands.

## Boundaries
- NEVER regenerate the genesis — restore from the archived chainspec verbatim (the genesis-hash invariant).
- NEVER trust an unverified restore — before serving, BOTH must pass: `verify_bundle_content` empty
  (manifest↔chain agreement) AND `verify_fixity` `intact=True` per channel (the real content re-derivation).
  The first alone is a near-tautology (same-snapshot compare); it is not fixity.
- Read-only vs operating is the operator's explicit choice at restore time (skip step 2 for read-only).
- Chain build/run is DELEGATED to the chain skills; this skill does content + verification + orchestration.
