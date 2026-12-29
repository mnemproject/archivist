# Forkless runtime upgrade

How to push new runtime logic (pallet changes, new pallets, new extrinsics) onto a **live**
chain without a hard fork — by swapping the on-chain Wasm via `sudo.sudo(system.setCode(<wasm>))`.
This is a privileged production change; treat it like one (prime directive #4).

Generic for any Metarium solochain; one chain's values are shown as the worked example.

## 0. Preconditions
- The runtime change is merged to the chain repo's `main`.
- You can name **what changed** and classify it (drives the safety gate in step 4):
  - **additive** — a new pallet (fresh index), new storage items (default-empty), new extrinsics,
    new logic. No existing storage layout changed, no new `on_runtime_upgrade` migration. *Low risk.*
  - **migrating** — an `on_runtime_upgrade` / `OnRuntimeUpgrade` that translates existing storage.
    *Needs a dry-run against live state (step 4).*
- You know where the **sudo seed** is (from that chain's key-custody record — its `ops/inventory.md` /
  local-memory registry entry; never hardcoded here). If you don't, that's an inventory failure — recover
  it *before* upgrading, don't go hunting mid-upgrade.
- **Confirm the live `Sudo::key` is a plain account, not a multisig.** A single seed can sign
  `sudo.sudo` only if sudo is a plain account; if it's a `pallet-multisig` account (this runtime ships
  multisig at pallet index 12), the submit is a k-of-n `as_multi` flow, not one seed. Query it first.
- **You know the chain's DATA book** (its channel and uuid) and can write to it. Every chain-specific
  file of this upgrade is filed there before enactment (step 3a); `ops/chain-set-code.py` refuses to sign
  until it is. A chain with no data book yet is the only exception (its very first runtime).
- **Pre-flight:** at least one **fully-synced** archive/RPC node + a healthy validator are up, and you
  do this in a **low-traffic window** so a stall is observable and recoverable. Have the rollback plan
  (step 8) in hand *before* you submit.

## 1. Bump `spec_version` (mandatory — else the upgrade is rejected)
On source that includes Metarium #15/#16 (both OPEN PRs, not merged into Metarium `main`), the
runtime's `VERSION` is generated from the **chain
manifest** (`chains/<chain>.toml`, kept in the chain's own data book; selected at build time with
`METARIUM_MANIFEST=<path>`), so `spec_version` is **not** edited in `runtime/src/lib.rs`: **increase
`spec_version`** (and `impl_version`) in the manifest. On Metarium `main` (and any source without
#16), edit `RuntimeVersion` in `runtime/src/lib.rs` instead.
`system.setCode` runs `can_set_code`, which **rejects an equal or lower `spec_version`**
(`SpecVersionNeedsToIncrease`). Check the live value first and go strictly above it:
```bash
curl -s -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"state_getRuntimeVersion","params":[]}' https://<rpc-host> \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['result']['specVersion'])"
```
Commit on a branch (e.g. `chore/runtime-vNNN`) and PR it so `main` matches what goes live.
*(worked example: live was `100`; bumped to `101`.)*

## 2. Build the runtime Wasm (on the build VM)
macOS *can* build the node/runtime with the right prereqs (LLVM/`libclang`, protobuf, cmake — see the
deployment skill's `references/gotchas.md` #13), but a full release build is slow + RAM-hungry and the
build VM is the production target anyway, so build there — use the chain's build VM (deployment skill;
e.g. `<build-vm>` in `<zone>`). Build just the runtime crate:
```bash
# on the build VM, in the chain checkout, on the bumped branch
# Metarium main (no #15): --features metadata-hash is REQUIRED for a Ledger-ready runtime.
# (#16 source, unmerged PR: prefix with METARIUM_MANIFEST=/path/to/<chain>.toml)
cargo build --release -p <runtime-crate> --features metadata-hash   # e.g. solochain-template-runtime
# artifact (the compressed Wasm you upload):
#   target/release/wbuild/<runtime-crate>/<runtime_crate_snake>.compact.compressed.wasm
```
**The runtime must carry the metadata hash (Ledger / hardware-wallet signing).** A runtime without it
rejects every Ledger Polkadot Generic app transaction (`Unknown: CannotLookup`) while software signers
keep working — nobody notices until a Ledger is plugged in. One chain lost it this way: spec 103
was built Ledger-ready (a mint was Ledger-signed on it), then 104–106 were plain builds from a
`build.rs` still saying `"UNIT"`. Source that includes Metarium #15/#16 (OPEN PRs, not merged; their
template `build.rs` reads `[token]` from `chains/<chain>.toml` / `$METARIUM_MANIFEST` and always hashes)
would do this automatically; on Metarium `main` it does NOT, so you must pass `--features
metadata-hash` yourself. Either way, **confirm the build log's `runtime <name> spec <n> (impl …)` line also reports the
metadata hash is on, with the token symbol and decimals matching the chain's `system_properties`.** On
`main` / any source without #15: set `enable_metadata_hash("<SYMBOL>", <decimals>)` in
`runtime/build.rs` to the live `system_properties` and build with `--features metadata-hash`.

**Always tear the build VM down afterward** (it's billed) — `gcloud compute instances stop`. Per the
VM-safety discipline, the build VM is the only one you start/stop; never touch validator/archive/rpc.

## 3. Pin + verify the artifact
Record the size and hashes so you (and the operator) can verify the *exact* Wasm before it's enacted:
```bash
W=target/release/wbuild/<runtime-crate>/<...>.compact.compressed.wasm
stat -c%s "$W"; sha256sum "$W"
python3 -c "import hashlib;print('0x'+hashlib.blake2b(open('$W','rb').read(),digest_size=32).hexdigest())"  # the on-chain :code hash
```
The **blake2-256** value is the `:code` storage hash — the canonical identity of the runtime (this is
the *compressed* blob, which is exactly what gets stored at `:code`). Record it **next to the exact
commit SHA you built from**, so the pin proves *provenance* (the right source), not just upload
integrity — build from a clean checkout at the merged commit, and ideally have a second rebuild confirm
the same hash. *(spec-101 build: commit `27d45b1` on `chore/runtime-v101`, blake2-256
`0x809e47fa…425f76126c`, 660 KB. spec-102: commit `61bd48b` on `chore/runtime-v102`, blake2-256 `0xcdb103633dbdfae287bfcc979d299a8f1969fdf4ef3775ef763b9ecbb11b461f`, 681 KB — the C1/C2 mnem-archivist lookup upgrade [BookUuidToChannel/ChannelBookUuid + channel_book_uuid_set; the ChannelMembership reverse-index double map + a migrate_to_v4 backfill], devnet-rehearsed, applied live in block `0x4acfb635…`, finalized healthy.)*

## 3a. File the runtime in the chain's DATA book — BEFORE `set_code` (hard rule)
**Every chain-specific file goes into that chain's own DATA book before a runtime is enacted.** The build
VM is torn down, branches move and scratch directories are cleaned; the data book is the one place the
chain's runtime can be rebuilt and audited from. A runtime enacted with nothing filed leaves the book's
manifest at the old spec and the enacted Wasm stored nowhere. So, after the rehearsal (step 4a) and before
step 5, push to the chain's data book, in one push:

| Path in the data book | What |
|---|---|
| `/runtime/manifest.toml` | the Metarium chain manifest this runtime was built from; `spec_version = <N>`; its header comment names the Metarium commit |
| `/runtime/upgrades/<YYYY-MM-DD>-spec-<N>.compact.compressed.wasm` | the exact compressed Wasm you will enact (its blake2-256 is the `:code` hash from step 3) |
| `/runtime/upgrades/<YYYY-MM-DD>-spec-<N>.md` | the pre-upgrade record, with the SAME date stem as the Wasm: build commit, manifest, the blake2-256 code hash written as `0x` + 64 hex, size, change class, rehearsal result |

Filing through the Reading Room is fine: each file becomes a document record at `<path>.yobj` that names
its sealed content, and the check reads that content (never the record JSON). A raw leaf at the path works
too.

Check it with `ops/chain-runtime-filed.py --book <uuid> --channel <n> --chain <spec_name> <N> <blake2>`
(it reads through the operator vault and writes nothing). `ops/chain-set-code.py` runs the same check
(`--data-book <channel> --data-book-uuid <uuid>`) after its Wasm-hash and spec checks and, after dialling
the chain, refuses unless the data book's host chain has the same genesis as the chain being upgraded,
all before the sudo key is read. It refuses, naming what is missing, when the manifest is not at spec `<N>`
or names another `spec_name`, the Wasm is absent or has a different blake2-256, or the record beside it
(same date stem) is absent or does not name the code hash. `--no-data-book-check` skips it, with a warning,
and is only for the very first runtime of a chain that has no data book yet; file the same files once the
book exists.

**After enactment (step 6)**, append to the same `.md` and push: the enactment block (number + hash), the
on-chain `:code` blake2-256 read back from the chain and that it equals the filed Wasm's, and the
post-upgrade read-back (`specVersion`, finality advancing). Any other upgrade path (a node-side script, a
browser submit) follows the same rule: file first, enact second, append the read-back third.

## 4. Safety gate (before touching production)
- **Additive** change → low risk: confirm no existing storage layout changed and there's no new
  migration. A pre-existing migration that guards on a storage version (e.g. metarium `migrate_to_v3`,
  `if on_chain < 3`) is a **no-op** if the live chain already passed it — verify the live pallet
  `StorageVersion` if unsure.
- **Migrating** change → **dry-run with `try-runtime` against live state** (read-only; fetches real
  state, runs the new `on_runtime_upgrade`, checks invariants). Two prerequisites the happy path skips:
  - `try-runtime-cli` is a **separate binary**, not vendored and not the in-repo `frame/try-runtime`
    crate. Install + pin it: `cargo install --git https://github.com/paritytech/try-runtime-cli --locked`.
    Its exact flags drift between versions — confirm with `try-runtime --help` before relying on the line below.
  - The `--runtime` wasm must be built **with the `try-runtime` feature** (so the `try_runtime_upgrade`/
    `TryState` hooks exist) — that is a *separate* build from step 2, and you do **not** enact it:
    `cargo build --release --features try-runtime -p <runtime-crate>`.
  ```bash
  try-runtime --runtime <try-runtime-wasm> on-runtime-upgrade --checks=all live --uri wss://<rpc-host>
  ```
  Fix any failure before proceeding. Never enact a migration you haven't dry-run on live state.
  (`live --uri` pulls full state — slow on a large chain.)

### 4a. Rehearse on a chopsticks fork of live state (any change, cheap)
Fork the live chain locally with the new Wasm swapped in — real state, nothing touches production:
```bash
# Node >= 24 (npm i node@24 in a scratch dir if the system node is older); npm 11 blocks dependency
#   install scripts by default, so run `npm install-scripts approve better-sqlite3` before chopsticks'
#   DB works (npm v11 docs, `npm-install-scripts`; check `npm help install-scripts` on your version).
cat > fork.yml <<YML
endpoint: wss://<rpc-host>
port: 8000
wasm-override: /path/to/<runtime>.compact.compressed.wasm
YML
npx @acala-network/chopsticks@1.6.4 -c fork.yml        # ws://127.0.0.1:8000, spec = the NEW version
```
Then against `ws://127.0.0.1:8000`: (1) **Ledger readiness** — in a Metarium checkout of the #15 PR
branch (`feat/ledger-ready-by-default`; the script is not on `main` until it merges):
`cd templates/solochain/scripts/ledger-ready && npm ci && node ledger-ready.mjs ws://127.0.0.1:8000`
must print `READY`;
(2) **metadata diff vs live** — pallets/calls/storage/events/constants identical except what the change
intends (a pure rebuild differs only in `System.Version`); (3) exercise the calls the change touches
(chopsticks `dev_setStorage` funds throwaway keys, `dev_newBlock` produces blocks). *(a chain's
spec 107, 2026-11-23: READY, only `System.Version` differed, full NFT ceremony create→mint→metadata→locks→transfer
passed with mode:1 Ledger-style signing.)*

## 5. Submit `system.setCode` as sudo
The call is `sudo.sudo(system.setCode(0x<wasm-bytes>))`, signed by the sudo account.
- **First, the data-book check (step 3a), whichever surface you then use:** run
  `ops/chain-runtime-filed.py --book <uuid> --channel <n> --chain <spec_name> <N> <blake2>` and get
  "all present". Do not submit without it.
- **Recommended surface: `ops/chain-set-code.py`** (`--data-book <channel> --data-book-uuid <uuid>`). It
  repeats that check, refuses a data book that lives on another chain (genesis compare), checks the Wasm's
  hash and embedded spec, matches the secret against the live `Sudo::key`, and asks once before signing.
  After the answer it dials the chain again and repeats the chain checks, so waiting at the question does no
  harm. It sends at most once: if it is stopped after sending, or ends without `LIVE`, check the
  chain (spec, `:code`, the sudo account's nonce) before running it again.
- **Prefer `system.setCode`** (runs the version/compat checks) over `setCodeWithoutChecks`.
- **The weight is fine — don't reach for `sudoUncheckedWeight`.** `setCode` is an `Operational` call
  with a declared weight (~0.16 s ref-time) well under the Operational per-extrinsic limit, and
  `sudo.sudo` inherits it — the plain submit passes the weight check. (`sudoUncheckedWeight` +
  `setCodeWithoutChecks` together is how chains get bricked; don't.)
- The seed is read **at signing time** from the secrets file — never on a command line or in the
  transcript (prime directive #4 / `rpc-playground.md`). If `Sudo::key` is a multisig (step 0), this is
  a co-signed `as_multi` over the same `sudo.sudo(setCode)` call, not a single-seed submit.
- Two surfaces:
  - **Polkadot-JS Apps** (only after the data-book check above; it runs no check of its own): `#/sudo` → `system.setCode`,
    toggle the `code` arg to *file upload*, upload the `.compact.compressed.wasm`, submit with the
    sudo account (added locally from its JSON/seed in the browser).
  - **Signing script** (`@polkadot/api` or substrate-interface): read the sudo seed from the secrets
    file, `api.tx.sudo.sudo(api.tx.system.setCode('0x'+wasmHex))`, sign + send. The upgrade enacts at
    the **next block** (the runtime swaps in for subsequent blocks).

## 6. Verify the upgrade took
```bash
# specVersion now the new value:
curl -s -d '{"jsonrpc":"2.0","id":1,"method":"state_getRuntimeVersion","params":[]}' \
  -H 'Content-Type: application/json' https://<rpc-host>
# chain still finalizing (best + finalized advancing, peers ≥1):
assets/chain-status.sh https://<rpc-host>
```
**Ledger check after EVERY upgrade** (the hash changes with the metadata):
`cd templates/solochain/scripts/ledger-ready && npm ci && node ledger-ready.mjs wss://<rpc-host>` →
`READY` (script at Metarium `templates/solochain/scripts/ledger-ready/ledger-ready.mjs`, on the #15 PR
branch `feat/ledger-ready-by-default` until it merges). `NOT READY` (`CannotLookup`) = this build dropped the metadata hash; fix with another upgrade
before anyone relies on a Ledger.
Confirm the new pallets/extrinsics appear in metadata (`state_getMetadata`, or Polkadot-JS shows them).
If `best` advances but `finalized` stalls after the swap, that's a runtime problem — investigate
(GRANDPA/runtime panic) before doing anything else.

## 7. Follow-up: redeploy the node binaries
`setCode` makes the new runtime live via the **on-chain Wasm** — nodes execute it even though their
*native* runtime is still the old spec (on-chain spec > native ⇒ Wasm wins). That's correct and safe,
but for performance + future builds, **rebuild the node binary** from the bumped branch and roll it
node-by-node (deployment skill / `references/node-operations.md`), then update `inventory.md`.

## 8. Rollback / recovery (plan this BEFORE you submit)
You **cannot** `setCode` back to the previous runtime — `can_set_code` rejects an equal-or-lower
`spec_version`. So before upgrading, keep the **previous** runtime wasm + its commit SHA + blake2-256
on hand, and know which recovery applies:
- **Roll forward (preferred):** build a *new, higher* `spec_version` that restores the old logic and
  `setCode` it normally (keeps the version checks). Use when the chain is still usable.
- **Forced rollback:** `system.setCodeWithoutChecks(<old-blob>)` — the only way to install a
  lower/equal-spec blob (it skips `can_set_code`). A deliberate emergency lever, not a routine step.

Failure modes and whether they're on-chain-recoverable:
- **Finalization stalls** (best block advances, `finalized` lags after the swap): GRANDPA is stuck but
  Aura keeps authoring on the best chain — you can **still author + apply** a corrective
  `setCode`/`setCodeWithoutChecks` on the best chain. **Recoverable.**
- **Block production halts** (the new runtime panics in `on_initialize`/execution → no block is
  produced at all): **no on-chain recovery** — this is the catastrophe the step-4 `try-runtime` dry-run
  and a synced fallback node exist to *prevent*. Mitigation is prevention; this is why migrating
  upgrades must be dry-run and why you keep a synced node + low-traffic window.

## Gotchas (each can cost a cycle or the chain)
- **`spec_version` must strictly increase** — equal/lower ⇒ `setCode` rejected. The single most common miss.
- **The LIVE runtime is not necessarily your dev branch.** Before building, confirm which branch is actually
  live by querying the chain (`state_getRuntimeVersion` + `state_getMetadata` for the calls/storage you
  expect), then **rebase your change onto that branch** and bump its spec. (For spec-102 the live base was
  `chore/runtime-v101`, *not* the older `feat/…` dev branch where the pallet work was drafted — building
  from the dev branch would have been a lower spec, rejected by `setCode`, and a regression.)
- **`setCodeWithoutChecks` installs silently + skips migrations.** It still writes `:code` and consumes
  the block, but the runtime's `on_runtime_upgrade`/migrations are gated on `spec_version` increasing —
  so a bad/same-spec blob goes live with **no version guard and no migration run**. Only ever use it for
  a deliberate same-spec hotfix or a forced rollback (step 8), never to get around a failing `setCode` check.
- **A migration is enacted irreversibly** — dry-run with `try-runtime` on live state first; additive
  upgrades skip this but confirm they're truly additive.
- **`setCode` enacts next block**, not immediately; the submitting extrinsic itself runs under the old runtime.
- **Record the blake2-256 `:code` hash** so the operator can verify the exact runtime that went live.
- **Tear the build VM down** after building; never start/stop the validator/archive/rpc nodes.
- **A build VM must not run `unattended-upgrades`.** One chain's `<build-vm>` was stopped
  (2026-11-23) while unattended-upgrade was swapping kernels: the old kernel was removed, the new one
  and `grub.cfg` never written, and every later boot stopped at a bare `grub>` prompt. The VM was
  recreated with a run-once startup script that removes `unattended-upgrades`; the broken disk is kept
  as `<build-vm>` (unattached) for its logs. Before stopping a build VM, check `pgrep -f unattended`.
- **Never attach a second disk made from the same image at boot.** Both carry the same root
  label/UUID, the boot picks the wrong one and drops to emergency mode. Attach it to the RUNNING VM
  and mount it by device: `mount -o ro,noload /dev/disk/by-id/google-<device-name>-part1 /mnt/old`.
- **The build VM has no GitHub key.** Clone public Metarium over https; ship a private branch as
  `git archive <commit>` + scp, and record the archive's sha256 next to the commit.
- **Reproduce in the original paths.** Panic locations (file paths) are compiled into the Wasm, so a
  byte-identical rebuild needs the same source dir and the same toolchain. Record `rustc --version`
  with each build: Metarium's root `rust-toolchain.toml` pins `1.86.0`, but
  `templates/solochain/env-setup/rust-toolchain.toml` says `channel = "stable"`, so which one applies
  depends on where the build ran.
- **Lost sudo seed = can't upgrade.** Keep the key-custody record current (`inventory.md`); this runbook
  assumes you can produce the sudo seed.
