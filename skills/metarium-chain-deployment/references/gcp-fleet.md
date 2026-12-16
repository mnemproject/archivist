# GCP fleet: build VM, artifacts, and nodes

## Project isolation — a NEW, dedicated project per chain (do this FIRST; NEVER reuse the active project)

**A GCP project is the blast-radius / isolation boundary** — the GCP realization of the provider-agnostic
"a NEW isolation boundary per chain" rule (SKILL.md *Cloud provider* table: AWS account, Azure subscription,
a dedicated VPS box). Every chain gets its OWN, freshly-created project, so its VMs / IPs / buckets / service
accounts can never collide with or clobber another deployment's — or your personal/production — resources,
and teardown is a single `gcloud projects delete`.
**Do NOT provision into the ambient/active project** (whatever `gcloud config get-value project` happens to
be) — that is exactly how a validator lands in someone's production project. **Default to creating a new
one**, named from the chain; only reuse an existing project on the operator's explicit, eyes-open say-so.
Create + select it, link billing, isolate the gcloud config to it, then enable APIs:

```bash
PROJECT="<chain>-chain"                          # from the chain name; globally-unique, lowercase, 6-30 chars
export CLOUDSDK_CONFIG=/tmp/$PROJECT-gcloud      # an ISOLATED gcloud config dir — never touch your default config
gcloud projects create "$PROJECT"                # the NEW dedicated project (add --organization/--folder if you use them)
gcloud billing projects link "$PROJECT" --billing-account=<BILLING_ACCOUNT_ID>   # required — else every compute call 403s
gcloud auth activate-service-account --key-file=<sa>.json   # the deployment SA, scoped to THIS project
gcloud config set project "$PROJECT"
bash assets/gcp-isolation-check.sh "$PROJECT"    # GATE — must PASS before enabling APIs / provisioning
gcloud services enable cloudresourcemanager.googleapis.com compute.googleapis.com iam.googleapis.com
```
**Do NOT run any gcloud command — not even a readiness check or `services enable` — against the project the
CLI is currently pointed at; create + select the dedicated one FIRST, then let
`assets/gcp-isolation-check.sh` confirm it's empty.** (A real run skipped this and enabled the Compute API on
a pre-existing project that had live workloads, before the operator caught it.) A brand-new project has Cloud
Resource Manager + Compute disabled — the `services enable` turns them on (else every `gcloud compute` call
403s). **Pass `--project="$PROJECT"` on every command** (the bundled `mnemctl` already requires `MNEM_PROJECT`
and never falls back to the active config — keep that discipline everywhere). Record the project id in the
deployment registry so teardown/`projects delete` is unambiguous.

## Build VM

```bash
gcloud compute instances create mnem-build \
  --zone=<region>-b --machine-type=n2-standard-16 \
  --image-family=ubuntu-2204-lts --image-project=ubuntu-os-cloud \
  --boot-disk-size=200GB --boot-disk-type=pd-ssd \
  --metadata-from-file=startup-script=assets/build-vm.sh
```
- `build-vm.sh` installs build deps (clang, protobuf-compiler, etc.) and rustup for
  the `ubuntu` user. **But `gcloud compute ssh` logs in as your *local* username**
  (e.g. `operator`), not `ubuntu`. Run build commands as the user that has the
  toolchain: `sudo -u ubuntu -H bash -lc '…'` (or install rustup for the login user).
- With a `rust-toolchain.toml` at the repo root, `rustup` auto-installs the pinned
  toolchain + wasm target + rust-src on the first `cargo` invocation — you don't
  pre-install a specific version.
- **Private repo onto the VM:** generate an ed25519 keypair on the VM, add the
  public key as a **read-only deploy key** (`gh repo deploy-key add … --repo <repo>`),
  clone via SSH. Clean and revocable — don't copy your GitHub token onto the VM.
- **Run the long build detached, and poll it ROBUSTLY.** This is the #1 source of *false* build failures —
  the build is fine but the poll misreports it. The rules below are learned from a run that hit several.
  ```bash
  setsid bash -c 'cargo build --release -p solochain-template-node > ~/build.log 2>&1' </dev/null >/dev/null 2>&1 &
  ```
  The first build is **~10–15 min on the n2 build VM** (observed on `n2-standard-16`); the binary lands
  at `target/release/solochain-template-node` (~87 MB).
  - **Check in every ~5 min — don't fire-and-forget.** A detached compile on a remote VM fails with NO
    signal of its own: the OOM-killer takes `cargo`, the disk fills (`No space left on device` mid-link), the
    SSH/network drops, or it silently exits. Each check: `tail ~/build.log` + `df -h` + `free -h`.
  - **Judge DONE by ARTIFACTS, never by process presence.** Done ⟺ the log ends in ``Finished `release`…``
    AND the binary exists at a non-trivial size (`test -s`). That pair is the only reliable signal.
  - **`pgrep` for liveness is a TRAP — it caused BOTH a false "still building" and a false "failed" here:**
    - `pgrep -f "cargo build"` **self-matches**: the pattern string is in the polling shell's own command
      line, so it always "finds" a match → reports RUNNING forever, even long after the build finished.
    - `pgrep -x <name>` matches the kernel `comm`, **truncated to 15 chars**, so `pgrep -x
      solochain-template-node` (26 chars) NEVER matches a running node. If you must probe a process, use
      `pgrep -f <unique substring that is NOT in your own check command>`.
  - **A dropped SSH (exit 255) is NOT a build failure.** The `setsid`-detached job runs independently of the
    SSH session — reconnect in a fresh call and check artifacts. Corollary: **never hold a long `sleep`
    inside one SSH session** (that invites the drop); detach the payload, poll in SEPARATE short SSH calls.
  - **`scp` a tiny check script and run it — don't inline `sudo -u ubuntu -H bash -lc "…"`.** Nested quotes,
    `$`, and especially `()` in an inline remote command break the remote parse (a stray `(12s later)` echo
    cost a whole check here). A file has none of that. Same for the private repo → VM: if a deploy key is
    blocked, `git archive <ref>` + `scp` a snapshot (non-persistent, no standing access).
  - **A poll's own timeout means "check again," not "failed."** Distinguish THREE states and only the last is
    a failure: BUILDING (log growing, no `Finished`), DONE (artifacts present), FAILED (`error[`/`error:` in
    the log, OR the process is gone AND no binary). A poll that hits its loop cap is still BUILDING.
- **Switching toolchains invalidates the whole cache** — a wrong-Rust build, then
  re-pin, is a full rebuild, not incremental.
- **Build BOTH binaries while the toolchain is hot** — a hybrid grow (a cloud node + a public media surface)
  needs the chain node AND the `mnem-media-server`. The media server lives in the *private* archivist repo
  (`vendor/mnem-media-server`), so the VM can't clone it — ship just its source up (tar the dir minus
  `target/`, scp, build as the `ubuntu` user): `cargo build --release` → `target/release/mnem-media-server`
  (~2 MB). Build it before tearing the VM down, and upload both binaries. Don't spin a fresh VM later just
  for the 2 MB media binary.

## Artifacts bucket + network

```bash
gcloud storage buckets create gs://<proj>-artifacts --location=<region> --uniform-bucket-level-access
# firewall
gcloud compute firewall-rules create mnem-allow-p2p  --network=default --action=ALLOW \
  --rules=tcp:30333 --source-ranges=0.0.0.0/0 --target-tags=mnem-node
gcloud compute firewall-rules create mnem-allow-web  --network=default --action=ALLOW \
  --rules=tcp:80,tcp:443 --source-ranges=0.0.0.0/0 --target-tags=mnem-public
# static IPs (stable bootnode addresses)
for n in validator-1 validator-2 archive-1 rpc-1; do
  gcloud compute addresses create mnem-$n-ip --region=<region>; done
```
Note: validators do **not** open RPC publicly (it binds to localhost). Only the
public node exposes RPC, fronted by nginx on 443. Port 9944 is never in the firewall.

## Getting artifacts into GCS

The build VM (created without `--service-account`) runs as the default compute SA
with **read-only** storage scope — it can't upload. Two clean options:
1. `gcloud compute scp` the binary + spec to your local machine, then
   `gcloud storage cp` from local (authed as owner). Simple, ~87 MB round-trip.
2. Attach a write-capable SA + `--scopes=cloud-platform` to the build VM at creation.

Upload `<chain>-node`, `chainspec-raw.json`, `nodekeys/<validator-name>` (the pre-generated libp2p keys),
**and `mnem-media-server`** (if this deployment serves content from the cloud) to `gs://<proj>-artifacts/`.

**scp permission trap:** files written by `sudo -u ubuntu` are owned by `ubuntu`
(mode 600); `gcloud compute scp` runs as your login user and can't read them. Copy
to a login-user-owned path first: `sudo cp … /tmp/x && sudo chown $(whoami) /tmp/x`,
then scp `/tmp/x`.

## Nodes (`mnemctl` + `node.sh`)

`assets/mnemctl` wraps instance creation; `assets/node.sh` is the startup-script
that every node runs. The node is configured entirely by instance **metadata**:

| metadata key     | meaning                                  | default            |
|------------------|------------------------------------------|--------------------|
| `mnem-role`      | `validator` / `archive` / `full`         | `full`             |
| `mnem-node-name` | node name (also keystore + nodekey id)   | hostname           |
| `mnem-bootnodes` | comma-separated multiaddrs               | none               |
| `mnem-bucket`    | artifacts bucket (your own)              | *(required)*       |

`node.sh` fetches the SA token from the metadata server and downloads artifacts via
the GCS JSON API (no gcloud/gsutil install needed). It then writes a `mnem-node`
systemd unit with role-specific flags:
- **validator:** `--validator` (RPC stays local).
- **archive:** `--pruning archive --blocks-pruning archive`, RPC external (for
  internal querying).
- **full:** `--pruning 1000 --rpc-external --rpc-methods safe --rpc-cors all`.

Deploy:
```bash
BN="/ip4/<v1-ip>/tcp/30333/p2p/<peerid1>,/ip4/<v2-ip>/tcp/30333/p2p/<peerid2>"
mnemctl up validator-1 --role validator --ip validator-1-ip
mnemctl up validator-2 --role validator --ip validator-2-ip --bootnodes "$BN"
mnemctl up archive-1   --role archive   --ip archive-1-ip   --bootnodes "$BN"
mnemctl up rpc-1       --role full      --ip rpc-1-ip       --bootnodes "$BN"
```
`mnemctl list` / `logs <name> -f` / `down <name>` for ops.

The node VMs need read access to the bucket; `mnemctl` attaches a SA with
`--scopes=cloud-platform`.

## Re-running a node's bootstrap after editing node.sh
```bash
gcloud compute instances add-metadata <vm> --metadata-from-file=startup-script=assets/node.sh
gcloud compute ssh <vm> --command="sudo google_metadata_script_runner startup"
```

## Health checks
- `gcloud compute ssh <vm> --command="sudo journalctl -u mnem-node -n 20"` →
  look for `🏆 Imported #N` and `finalized #M` (validators) or rising `best:` (others).
- All nodes must share one **genesis hash** (the `best: #0 (0x…)` at startup).
- Public RPC: `curl -s -d '{"id":1,"jsonrpc":"2.0","method":"system_health"}' \
  -H 'Content-Type: application/json' http://<rpc-ip>/`.
