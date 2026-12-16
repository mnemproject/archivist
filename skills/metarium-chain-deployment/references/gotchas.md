# Gotchas (each one cost a cycle in the real deployment)

## 1. Pin the Rust toolchain — newer Rust won't build the SDK
The Metarium snapshot (polkadot-sdk ~Sep 2025) does **not** compile on current
stable Rust. Newer Rust makes `#[deprecated]` on a type parameter in
`substrate/frame/executive/src/lib.rs` a hard error
(`#[deny(useless_deprecated)]`): `error: could not compile frame-executive`. The
repo ships no root `rust-toolchain.toml`, so `channel = "stable"` grabs the latest.
**Fix:** drop `assets/rust-toolchain.toml` (pins `1.86.0`, a contemporary of the
SDK) at the repo root and commit it — also makes on-demand builds reproducible.
rustup auto-installs the pinned toolchain on the next `cargo` run.
*Symptom:* the build error is in upstream `frame-executive`, not your code → it's a
toolchain mismatch, not a wiring bug.

## 2. `gcloud compute ssh` logs in as your local user, not `ubuntu`
The build-VM startup script installs rustup for `ubuntu`, but ssh logs in as your
local username. `rustc` "not found" / wrong user. **Fix:** run build commands as
`sudo -u ubuntu -H bash -lc '…'`, or install the toolchain for the login user too.

## 3. `pkill -f cargo` matches your own ssh command
Killing the build with `pkill -9 -f cargo` (or any `-f <pattern>`) **self-matches**:
your remote bash command line contains the word "cargo", so pkill kills the shell
before the rest of the command (e.g. the `git pull`) runs — silently. **Fix:** kill
by exact process name: `pkill -9 -x cargo; pkill -9 -x rustc`. (`-x` matches the
process *name*, not the full args.)

## 4. GCE metadata reads need `curl -f`
Reading an **optional** instance attribute that isn't set returns the metadata
server's **404 HTML page** with a 200-ish handler — without `-f`, that HTML becomes
the "value", so `BUCKET="${BUCKET:-default}"` never applies the default (the var is
non-empty, full of HTML), and downstream URLs are garbage. **Fix:** the metadata
helper must use `curl -sf …` so a missing attribute yields empty and the `:-default`
kicks in.
*Symptom:* setup log shows a Google "Error 404" HTML page; `bucket=` looks like markup.

## 5. The GCS downloader must delete its output on non-200
A `curl -o dest` without `-f` writes the response **body even on failure**. For an
optional object (e.g. a node key that doesn't exist → 404), this leaves a garbage,
**root-owned** file at `dest`. Then `[ ! -f dest ]` is false (so the download is
skipped) or the fallback `key generate --file dest` hits `PermissionDenied` (mnem
can't overwrite a root-owned file). **Fix:** in the downloader, `rm -f "$dest"` on
any non-200 before returning/retrying.
*Symptom:* `Error: Io(Os { code: 13, kind: PermissionDenied })` generating the node key.

## 6. Commas break `gcloud --metadata`
`--metadata=k1=v1,k2=v2` splits values on commas. A **multi-bootnode** value
(`/ip4/…/p2p/…,/ip4/…/p2p/…`) gets shredded → "invalid metadata" and the instance
isn't created (a single bootnode works, hiding the bug). **Fix:** pass
comma-containing values via `--metadata-from-file=<key>=<tmpfile>` (commas in file
content are fine). `mnemctl` does this for bootnodes.

## 7. Early-boot timing: SA token / IAM lag
The startup-script can run before the instance SA token or its bucket IAM is ready,
so the first artifact fetch 401s/403s. **Fix:** retry the token fetch and each GCS
download (e.g. up to ~30× with 5s sleeps) instead of failing the bootstrap.

## 8. Don't `jq`-edit u128 balances
jq parses numbers as f64; balances like `10**21` lose precision and the genesis
won't match. **Fix:** patch the chain-spec JSON with **Python** (arbitrary-precision
ints, exact integer literals).

## 9. Genesis order: ValidatorSet before Session
`pallet_session` genesis calls `SessionManager::new_session(0)`, which reads the
validator-set storage. If Session's pallet is declared before ValidatorSet, that
storage is empty at genesis → no authorities → no block production. **Fix:** declare
`ValidatorSet` at a lower `pallet_index` than `Session`. And leave `aura`/`grandpa`
genesis authorities **empty** — session fills them; setting both leads to confusion.

## 10. scp can't read `ubuntu`-owned files
Files created by `sudo -u ubuntu` are mode-600 `ubuntu`; `gcloud compute scp` runs
as your login user → "Permission denied". **Fix:** `sudo cp` to `/tmp`, `sudo chown
$(whoami)`, then scp. (And: a `rm` of a root-owned file as the login user fails
silently with `-f` — verify deletions of privileged files.)

## 11. Validators are live but stuck at #0
If `mnem-node` is `active`, peers are connected, genesis hash matches, but `best:`
stays `#0` — the validators have no session keys in their keystore. Insert aura +
gran (see `keys-and-genesis.md` §4) and restart. (Blocks importing but `finalized`
stuck instead means GRANDPA keys/wiring; blocks not produced at all means AURA
keys.)

## 12. `solochain-template-node` pulls polkadot/cumulus crates — that's fine
The dependency graph compiles some `polkadot-node-*` / `cumulus-*` crates even for a
solochain. It looks wrong but the build is correctly scoped (`-p
solochain-template-node`) and produces the right binary; don't chase it.

## 13. macOS build: `librocksdb-sys` needs `libclang.dylib` (LLVM, not Apple clang)
Compiling the node on macOS fails in `librocksdb-sys` — bindgen can't find `libclang.dylib`
to generate the rocksdb bindings, because Apple's `/usr/bin/clang` doesn't ship a discoverable
`libclang` for bindgen. (On the Linux build VM this is the `clang libclang-dev llvm` apt deps in
`assets/build-vm.sh`; macOS needs the equivalent.) **Fix — point bindgen at a libclang AND let the build
script find it at runtime.** Two libclang sources work: the **Xcode Command Line Tools** (already present
if `xcode-select --install` ran — no Homebrew needed) or **`brew install llvm`**.
```bash
# source A — Command Line Tools libclang (universal arm64; what a fresh Mac already has):
export LIBCLANG_PATH="$(xcode-select -p)/usr/lib"
# source B — Homebrew LLVM instead: brew install llvm && export LIBCLANG_PATH="$(brew --prefix llvm)/lib"
export DYLD_FALLBACK_LIBRARY_PATH="$LIBCLANG_PATH"   # so the build-script BINARY resolves libclang.dylib at
                                                     # runtime — LIBCLANG_PATH alone isn't enough (@rpath)
brew install protobuf cmake 2>/dev/null || true       # native deps some crates need
# if a build already FAILED, its librocksdb-sys/clang-sys build scripts are cached + still broken — force a
# recompile so they pick up the libclang you just set:
cargo clean -p librocksdb-sys 2>/dev/null; cargo clean -p clang-sys 2>/dev/null
cargo build --release -p solochain-template-node
# (add the two exports to your shell profile so future builds see them)
```
*Symptom:* `Unable to find libclang`, or — after setting only `LIBCLANG_PATH` — a `dyld`/`@rpath` failure
loading `libclang.dylib` from a cached rocksdb build script (the `cargo clean` + `DYLD_FALLBACK_LIBRARY_PATH`
are what finish the fix). macOS builds **do** work with these prereqs — `--dev` and local-first chains build
fine; the build VM is just faster and is the production target anyway, so don't rebuild the whole SDK on a
laptop for a release binary (see the disk-cost note in the operator skill).

> **macOS SIP strips `DYLD_*` across `nohup`/`env`/`sh` — symlink libclang into `~/lib` instead.** If you
> launch the build through a **SIP-protected system binary** (`/usr/bin/nohup`, `/bin/sh`, `/usr/bin/env`,
> `/usr/bin/sandbox-exec`…), macOS System Integrity Protection **drops every `DYLD_*` variable** across that
> exec — so `DYLD_FALLBACK_LIBRARY_PATH` never reaches the rocksdb build script and it still fails (the dyld
> error reveals it: the paths tried are the *default* fallback `$HOME/lib : /usr/local/lib : /usr/lib`, NOT
> the dir you exported). This cost the `studio-chain` cold-start a whole build cycle. **Robust fix that
> survives SIP — symlink libclang into a default-fallback dir (`~/lib`), no `DYLD_*` needed:**
> ```bash
> mkdir -p ~/lib && ln -sf "$LIBCLANG_PATH/libclang.dylib" ~/lib/libclang.dylib   # ~/lib is already in dyld's default fallback
> cargo clean -p librocksdb-sys 2>/dev/null; cargo clean -p clang-sys 2>/dev/null  # drop the cached-broken build scripts
> ```
> Then run `cargo build` **directly** (keep `LIBCLANG_PATH` for bindgen) — NOT wrapped in `nohup`. To run it
> in the background, use the harness's own background tracking (which does not exec through a SIP binary), not
> `nohup … &`; that also keeps the completion notification (a double-`nohup &` detaches the real `cargo`, so
> the wrapper returns `exit 0` immediately — see #14 — and you lose the ping).

## 14. Don't trust a long build's exit code through `| tail` / `| grep`
Piping a long `cargo build` through `| tail` (or running it backgrounded and reading the tail) reports the
exit code of `tail`, not the build — so a FAILED build looks like it succeeded (`exit 0`). This bit the
cold-start run twice (media server + node). **Fix:** after any build, VERIFY the artifact directly —
`test -x ./target/release/<binary> && ./target/release/<binary> --version` — rather than trusting a piped
exit code. The binary's presence + a working `--version` is the real success signal.

## 15. `gcloud config set project` is not reliable — pass `--project=` on every command
`gcloud config set project <p>` writes the *active* config, which an env var (`CLOUDSDK_CORE_PROJECT`),
a different `CLOUDSDK_CONFIG`, or another active configuration can silently override — so the next
`gcloud` call can run against the WRONG project (the hybrid-cloud run watched the active project "revert"
to a sibling). **Fix:** never rely on the active project — **pass `--project=<proj>` explicitly on every
`gcloud` call** (this skill's `assets/mnemctl` already does — `G=(gcloud --project="$PROJECT")` — as does
the operator skill's `node-operations.md`), or isolate a config with
`export CLOUDSDK_CONFIG=/tmp/<proj>-gcloud`. Verify with `gcloud config get-value project` before anything
billable, and prefer the explicit flag regardless.

And the project you pass must be the right KIND: a **NEW, dedicated project for this chain**, not the
ambient/active one — see `gcp-fleet.md` "Project isolation". #15 keeps you from hitting the wrong project by
accident; the new-project rule keeps you from provisioning into a *shared/production* project on purpose.
Together: create a fresh `<chain>-chain` project, then pass `--project=` to it on every call.

## 16. A persistent (non-`--dev`) validator needs a node network key generated first
Starting a real persistent node (`--base-path … --chain <raw> --validator`, i.e. NOT `--dev`) fails fast
with **`NetworkKeyNotFound`** — unlike `--dev`, the node will **not** auto-generate its libp2p network
identity, and there's no key at `<base-path>/chains/<id>/network/secret_ed25519` yet. This stopped the
`studio-chain` first boot. **Fix — generate the node key once before the first start:**
```bash
mkdir -p "<base-path>/chains/<chain-id>/network"
./target/release/solochain-template-node key generate-node-key \
    --file "<base-path>/chains/<chain-id>/network/secret_ed25519"   # prints the peer id (12D3Koo…)
```
It's a stable identity — generate it once and keep it with the deployment (the peer id is what bootnodes
reference). `--dev` sidesteps this (ephemeral key), which is why throwaway dev chains don't hit it.

## 17. A `--validator` REFUSES `--rpc-external` (Substrate safety guard)
On a `<chain>-testnet` stand-up, adding `--rpc-external` to a `--validator` node crash-looped it with:
`Error: --rpc-external option shouldn't be used if the node is running as a validator. Use
--unsafe-rpc-external or --rpc-methods=unsafe …`. Substrate guards a validator against accidentally
exposing its RPC. **Fix — pick per the T1 role:**
- Validator-only (RPC not needed off-box): omit `--rpc-external` → RPC binds `127.0.0.1` (the safe default;
  query it via ssh + `curl 127.0.0.1:9944`).
- A T1 combined node that MUST also serve RPC (index/clients): `--unsafe-rpc-external --rpc-methods safe
  --rpc-cors all`. "unsafe" here means "bind non-localhost"; `--rpc-methods safe` still withholds the
  dangerous methods (no `author_insertKey` etc.). Keep the public firewall CLOSED and reach it in-VPC (or
  front it with nginx+TLS) rather than opening `9944` to `0.0.0.0/0`.
- **`--rpc-cors all` is REQUIRED, not optional, once bound externally** — omitting it makes the WebSocket
  handshake from any non-localhost client (a Cloud Run service, polkadot-js, the explorer) **403 with
  `"Provided Host header is not whitelisted"`**, which reads like a firewall/networking problem and sends
  you down the wrong rabbit hole. It cost a debug round on the first tenant. Set it whenever RPC is external.
- **Reaching the node from Cloud Run** (the tenant index/services) is a Serverless VPC connector +
  `--vpc-egress private-ranges-only` + a firewall for the connector CIDR → tcp:9944 — see mnem-gcp-deploy
  footgun #13. The node RPC stays in-VPC (no public firewall); clients on the VPC reach `10.x:9944`.
Note: on a locked-down operator machine an automation classifier may block a shell command merely
*containing* `--unsafe-rpc-external` or a `0.0.0.0/0` firewall create — expect to hand those to the operator.

## 18. mnem TENANT archives: the chain's durable home is a CODEBOOK, not GitHub
For a **mnem tenant archive** (a per-custodian own-chain stood up by the mnem-cloud provisioning loop), the
recovery/identity home for the chain-creating code + genesis is a **codebook** — a mnembook of code served
by the tenant's OWN content plane, versioned via the `kilai` git-over-books flow — pushed as the archive's
**first non-system channel** (after the custodian's system channels: request-book, inventory). Do NOT rely
on a GitHub fork as the source of truth for a tenant chain: the archive should be self-describing from its
own chain+content plane, not an external host. Sequence: chain up → **services up (content plane)** → custodian
channels created → push the fork tree (identity rename + genesis spec + build recipe) to a codebook as the
first non-system channel. The GitHub §7 flow below is the STANDALONE (non-tenant) path; keep it for chains
you run directly, but for tenant archives substitute the codebook. (The kilai push needs the index+media
server, so it is genuinely gated on SERVICES_READY — it cannot precede the content plane.)

**Push the fork tree the fast way — the ONE-cascade rule (mnem-kilai SKILL).** A chain fork is a big tree
(polkadot-sdk ≈ 8k files). Do NOT file it per-path (kilai's old per-file loop re-cascades the whole tree
each call → O(N²), hours). Land it in ONE cascade + ONE anchor with parallel transfer: seal all files
(parallel) → `TreeBook.apply_leaves(add=[…])` once → `gcloud storage rsync` the local store up to GCS
(layout is byte-identical) → a single `push`/`anchor_book` (auto-splits >2046 leaves into chained
lock-free commits). Proven on a `<chain>-testnet`: 8,127 files in ~1 min (vs a 1–2 h projection), cloned
back in ~21 s (parallel rsync down + local `book.load`). Note: a macOS/APFS checkout of polkadot-sdk
drops case-colliding paths at `git checkout` — push from a case-sensitive FS to capture every file (the
genesis wasm in `chainspec-raw.json` is authoritative regardless).
