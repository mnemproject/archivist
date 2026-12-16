# Keys, genesis chain spec, and session keys

Done on the build VM (it has the binary). `B=~/<chain>/target/release/solochain-template-node`.

## 1. Generate keys

Per the chain you need: a sudo account, and for each genesis validator an sr25519
account (doubles as the AURA key) plus an ed25519 GRANDPA key derived from the same
mnemonic.

```bash
gen() { $B key generate --scheme sr25519 --words 24 --output-type json; }   # D8: new seeds are 24 words
insp_ed() { $B key inspect --scheme ed25519 --output-type json "$1"; }

SUDO=$(gen)
V1=$(gen); V1P=$(echo "$V1"|jq -r .secretPhrase); V1G=$(insp_ed "$V1P")
V2=$(gen); V2P=$(echo "$V2"|jq -r .secretPhrase); V2G=$(insp_ed "$V2P")
# Persist EVERYTHING (secrets + public) to a 600 file, print only public fields.
jq -n --argjson sudo "$SUDO" --argjson v1 "$V1" --argjson v1g "$V1G" \
      --argjson v2 "$V2" --argjson v2g "$V2G" \
  '{sudo:$sudo, validators:[{account:$v1,grandpa:$v1g},{account:$v2,grandpa:$v2g}]}' \
  > ~/keys-secret.json
chmod 600 ~/keys-secret.json
```
Each record has `secretPhrase`, `secretSeed`, `publicKey` (hex), `ss58Address`.
Download the secret file to your local machine and keep it OUT of the repo and OUT
of GCS. (Watch the scp-ownership trap from `gcp-fleet.md`.)

## 2. Build and patch the chain spec

```bash
$B build-spec --chain local --disable-default-bootnode > ~/plain.json
```
The genesis lives at `genesis.runtimeGenesis.patch` with sub-objects `balances`,
`validatorSet`, `session`, `sudo`. In `session.keys`, the aura/grandpa values are
**SS58-encoded public keys** — the aura key equals the account's ss58 (we reuse the
sr25519 key), and grandpa is the ed25519 ss58 (`grandpa.ss58Address`).

**Patch with Python, never jq** — jq stores numbers as f64 and corrupts u128
balances. The genesis deserializer wants integer literals.

**Token policy (MAI):** the gas token is `MAI` (12 decimals, SS58 42). Genesis
issuance is intentionally **exactly 100 MAI, all to sudo** — supply is expanded
later via sudo (`Balances.force_set_balance` as root), never by a bigger genesis.
Validators start at 0 (they don't need a balance to author/finalize). Keep this
consistent with the `--dev`/`--local` presets and the localhost deployment.

```python
import json
plain = json.load(open("plain.json")); keys = json.load(open("keys-secret.json"))
sudo = keys["sudo"]["ss58Address"]; vs = keys["validators"]
acct = lambda v: v["account"]["ss58Address"]; gran = lambda v: v["grandpa"]["ss58Address"]
MAI = 10**12  # 12 decimals
plain.update(name="<chain>", id="<chain>", chainType="Live", protocolId="mnem",
             properties={"tokenSymbol":"MAI","tokenDecimals":12,"ss58Format":42}, bootNodes=[])
plain["genesis"]["runtimeGenesis"]["patch"] = {
  "balances": {"balances": [[sudo, 100*MAI]]},            # exactly 100 MAI, all to sudo
  "validatorSet": {"initialValidators": [acct(v) for v in vs]},
  "session": {"keys": [[acct(v), acct(v), {"aura": acct(v), "grandpa": gran(v)}] for v in vs]},
  "sudo": {"key": sudo},
  # OPTIONAL — pre-seed the founder's principal channel pointer (see below). Omit for no seed.
  # "metarium": {"principalChannels": [[founder, 1]]},   # founder address → channel 1
}
json.dump(plain, open("<chain>-spec.json","w"), indent=2)
```
```bash
$B build-spec --chain ~/<chain>-spec.json --raw --disable-default-bootnode > ~/chainspec-raw.json
```

### Pre-seed the founder's principal channel (optional, genesis)

`pallet-metarium` carries a `GenesisConfig { principal_channels: Vec<(AccountId, u64)> }` (**LIVE on
`MetariumProject/Metarium` main — the inventory map added in PRs #1+#2 was renamed to
`PrincipalChannelOf`/`principal_channels` in PR #5 (`c8e7594`); fork `main`, not the #1/#2 tag**) that writes
`address → principal-channel id` into `PrincipalChannelOf` at genesis. Seeding the founder here means
**address → inventory resolution works on the fresh chain with zero runtime upgrade** — federation never
needs a forkless `setCode` to onboard a new operator. Add `"metarium": {"principalChannels": [[founder_ss58,
1]]}` to the patch above.

- **Genesis writes the pointer, not the channel** — the founder still creates the actual channel as their
  first post-genesis act (`metarium.channelAdded`). It is **id 1** by the sequential-id rule, but `1` is not
  special-cased anywhere; it's just the id recorded in the map.
- **Default = ship NO live seed.** Leave `principalChannels` out (or seed only a throwaway dev account in
  the `--dev`/`--local` preset). Operators seed their **own** founder entry in *their* genesis spec — keep
  real operator addresses out of the public template. The signed runtime path
  (`set_principal_channel`, self-keyed, call_index 32) sets/migrates the pointer on a *live* chain instead;
  it lives in the operator skill (`references/pallet-api.md` + `references/rpc-playground.md`).

Field-name note: the genesis JSON is camelCase (as with `validatorSet`/`initialValidators`), so the runtime
field `principal_channels` is keyed `principalChannels` under the `metarium` pallet. See
`runtime-wiring.md` §6 and `docs/identity-and-inventory.md` §6.

## 3. Stable node keys (bootnode peer IDs)

```bash
for n in validator-1 validator-2; do
  $B key generate-node-key --file ~/nk-$n >/dev/null
  echo "$n: $($B key inspect-node-key --file ~/nk-$n)"   # → 12D3Koo… peer id
done
```
Upload each to `gs://<proj>-artifacts/nodekeys/<name>`; `node.sh` downloads it so the
validator boots with a fixed peer ID. Bootnodes are then
`/ip4/<static-ip>/tcp/30333/p2p/<peerid>`.

## 4. Insert validator session keys (post-boot)

A validator authors only once its aura + grandpa keys are in its keystore. The
genesis ones are derived from each validator's secret phrase. Insert without putting
the phrase on the command line or in the transcript — scp a one-line phrase file:

```bash
umask 077
jq -r '.validators[0].account.secretPhrase' keys-secret.json > /tmp/ph1
gcloud compute scp /tmp/ph1 validator-1:/tmp/ph --zone=<zone>
gcloud compute ssh validator-1 --zone=<zone> --command='
  P=$(cat /tmp/ph)
  sudo -u mnem /opt/mnem/metarium-node key insert --base-path /var/lib/mnem \
    --chain /opt/mnem/chainspec-raw.json --scheme sr25519 --key-type aura --suri "$P"
  sudo -u mnem /opt/mnem/metarium-node key insert --base-path /var/lib/mnem \
    --chain /opt/mnem/chainspec-raw.json --scheme ed25519 --key-type gran --suri "$P"
  shred -u /tmp/ph; sudo systemctl restart mnem-node'
rm -f /tmp/ph1
```
Run the `key insert` as the `mnem` user so the keystore files land under
`/var/lib/mnem/chains/<chain>/keystore` with correct ownership. After restart the
validators begin producing and finalizing blocks.

## Local single-validator run (one box, native binary — the local-first path)

For a LOCAL archive you build natively and run the node directly — the GCP `node.sh` / `mnemctl` fleet
tooling does NOT apply. A single authority both produces (AURA) and finalizes (GRANDPA) on its own.

```bash
# 0. the binary lands at the WORKSPACE ROOT after `cargo build --release -p solochain-template-node`,
#    NOT under templates/solochain:
B=./target/release/solochain-template-node
DEP=~/.mnem-archivist/<archive>            # this deployment's workspace

# 1. genesis with ONE validator authority (build-spec --raw as in §1–2) → $DEP/chainspec-raw.json

# 2. NODE KEY — newer Substrate will NOT auto-generate a validator's libp2p network key (a security guard),
#    so make a stable one and pass it explicitly (also gives a fixed peer id, good for a permanent node):
$B key generate-node-key --file $DEP/node-key

# 3. session keys for the single authority into its keystore (sr25519 aura + ed25519 gran) from the
#    validator's secret phrase — keep the phrase OUT of the transcript (read from a 0600 file, then unset):
P="$(jq -r '.validators[0].account.secretPhrase' $DEP/keys-secret.json)"
$B key insert --base-path $DEP/chain --chain $DEP/chainspec-raw.json --scheme sr25519 --key-type aura --suri "$P"
$B key insert --base-path $DEP/chain --chain $DEP/chainspec-raw.json --scheme ed25519 --key-type gran --suri "$P"
unset P

# 4. run as a persistent validator (background):
$B --validator --chain $DEP/chainspec-raw.json --base-path $DEP/chain \
   --node-key-file $DEP/node-key --rpc-port 9944 --rpc-cors all &

# 5. GATE: tail the log until best# AND finalized# BOTH advance — a solo authority finalizes itself, so
#    "best: #N" climbing + "finalized #M" climbing is the only chain check you need.
```
**macOS:** the build needs the libclang/DYLD prereqs — see `gotchas.md` #13. **Persistence:** these are
foreground processes; wrap in `launchd`/`systemd` if the archive must survive a reboot unattended.

## Adding a validator later (live chain)
No genesis edit. On the new (already-syncing) node:
`author_rotateKeys` → validator account submits `session.setKeys(<result>, "0x")` →
sudo `validatorSet.addValidator(<account>)`. Active at the next session boundary.
