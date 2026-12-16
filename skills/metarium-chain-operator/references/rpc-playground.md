# RPC playground — talking to the chain as sudo

You hold sudo, so you can drive the whole chain. This file is the practical how-to:
connecting, the sudo pattern, chain-wide ops, and recipes for the **metarium** and
**NFT** pallets. The exact call/storage/event surface is in `references/pallet-api.md` —
this file shows the *paths through* it. Resolve the chain (registry) first to get the RPC
endpoint and the binary location.

## Ways to connect

1. **Raw JSON-RPC over curl** — best for read-only checks and scripting. Public node only
   (validators bind RPC to localhost):
   ```bash
   RPC="https://<public-rpc-host>"
   curl -s -H 'Content-Type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"<method>","params":[<...>]}' "$RPC"
   ```
   Useful methods: `system_health`, `system_chain`, `system_properties`, `system_version`,
   `chain_getHeader`, `chain_getFinalizedHead`, `chain_getBlockHash` (param `[0]` → genesis
   hash), `state_getStorage`, `state_getMetadata`, `state_call` (runtime APIs),
   `author_rotateKeys` (on the node itself), `author_submitExtrinsic`.
   - If DNS doesn't resolve locally: `--resolve <host>:443:<rpc-ip>`. Verify the cert CN
     with `openssl s_client` if a host mismatch appears (the working host may differ from
     repo docs).

2. **Polkadot-JS Apps** — the interactive way to *play*, build/sign extrinsics, run sudo,
   and read storage/events with a UI:
   `https://polkadot.js.org/apps/?rpc=wss%3A%2F%2F<public-rpc-host>#/extrinsics`
   (`#/sudo`, `#/chainstate`, `#/explorer`). Point it at `wss://<host>`. This is the
   recommended surface to hand the user for hands-on exploration.

3. **The node binary's `key` / state subcommands** — `key generate`, `key inspect`,
   `key insert`, `export-blocks`, `import-blocks`. Used in keys/genesis and recovery.

4. **A signing script (`@polkadot/api`)** for automation — connect to `wss://<host>`,
   build the call, sign with a keypair from a seed read out-of-band. Keep seeds off the
   command line and out of the transcript; read from the secrets file at runtime.

## The sudo pattern

Privileged calls (anything `ForceOrigin`/`EnsureRoot`) must be wrapped:
`sudo.sudo(<inner call>)`, signed by the sudo account. In Polkadot-JS use the **Sudo**
tab (it wraps automatically). The inner call is the pallet extrinsic you actually want.
On a typical Metarium solochain the privileged origins are: `pallet-sudo` (everything), `validator-set`
`AddRemoveOrigin = EnsureRoot`, nfts `ForceOrigin = EnsureRoot`, and every metarium
`force_*` call (`ensure_root`). Treat each as a production change.

> Seeds never go on a command line or into the transcript. Read them from the off-repo
> secrets file at the moment of signing; in Polkadot-JS, add the sudo account from its
> JSON/seed locally in the browser.

## Chain-wide sudo ops (the common ones)

| Goal | Call (wrap in `sudo.sudo`) |
|---|---|
| **Grow token supply** | `balances.forceSetBalance(who, new_free)` — sets an account's free balance; supply is expanded this way, never by a bigger genesis. Amount is in plancks (1 MAI = 1e12). |
| **Add a validator** | `validatorSet.addValidator(account)` — after the node has `session.setKeys`. Active next session (Period=100 ≈ 10 min). |
| **Remove a validator** | `validatorSet.removeValidator(account)` — respect `MinValidators=1`. |
| **Rotate sudo** | `sudo.setKey(new_sudo)` (itself wrapped in `sudo.sudo`). |
| **Forkless runtime upgrade** | bump `spec_version` → rebuild wasm → `sudo.sudo(system.setCode(<wasm>))`. **Full runbook: `references/runtime-upgrade.md`.** |
| **Read an account balance** | `state` query `system.account(addr)` → `data.free` (no sudo needed). |
| **Inspect validators** | query `session.validators` / `validatorSet.validators`. |

Plancks ↔ MAI: `MAI = 1e12 plancks`; existential deposit = `MILLI_UNIT = 1e9` (1 mMAI).

## Metarium pallet recipes

Domain model: a **Scribe** is an authorized account (root-managed set); a scribe with an
IP/SSH key is a **Node**; a **Custodian** is a scribe that can create **Channels**
(`u64` id). A channel has a custodian (owner), configurator (manages actants/listeners,
pause), and maker (metadata). **Actants** write, **Listeners** read. An **Arikuri** is a
content hash ("Kuri") attached to a channel. (This is the upstream-`main` v3 surface — if
the deployed chain forked the older v1, calls are "Topic"-based; confirm against
`pallet-api.md`'s version warning.)

Bootstrap a content channel (sudo seeds the scribe/custodian sets; then signed calls):
1. `sudo.sudo(metarium.forceAddNodeToScribeSet(node))` — authorize each operator node.
2. `sudo.sudo(metarium.forceAddNodeToCustodianSet(custodian))` — promote one to custodian.
3. *(node, signed)* `metarium.nodeUpdated(ssh_pub_key, ip_address)` — register its NodeInfo.
4. *(custodian, signed)* `metarium.channelAdded(configurator)` — creates a channel; note
   the `ChannelCreated(id)` event for the new `id`.
5. *(configurator, signed)* `metarium.nodeAddedToChannelActantSet(id, actant)` and
   `metarium.nodeAddedToChannelListenerSet(id, listener)`.
6. *(actant, signed)* `metarium.arikuriAdded(kuri, id)` — attach a content hash
   (`kuri` ≤ `MaxKuriLength`=128 bytes, hex/byte array).
7. *(maker, signed)* `metarium.channelMetadataUpdated(id, kuri)` — set channel metadata
   to an existing arikuri.

Inspect: `metarium.channels(id)`, `metarium.totalChannels`, `metarium.arikuris(id, kuri)`,
`metarium.isNodeInScribeSet(acct)`, `metarium.nodeInfo(acct)`. Full call/storage/event/
error tables: `pallet-api.md` → "Metarium pallet".

## Inventory resolution (`PrincipalChannelOf`, call_index 32)

An operator's infrastructure-inventory book is one channel; `PrincipalChannelOf` maps **address → that
channel id** so any address resolves to its inventory with one O(1) read. On `MetariumProject/Metarium@main`
the map (added in PRs #1+#2) was renamed to `PrincipalChannelOf`/`setPrincipalChannel`/`PrincipalChannelSet`
in PR #5 (`c8e7594`) — fork `main` (additive, no migration). Full surface: `pallet-api.md` → "Inventory resolution".

**Resolve** (read-only, no sudo, no signing):
```bash
# address → its inventory channel id (None ⇒ inventory not bootstrapped)
# Polkadot-JS: Chain state → metarium.principalChannelOf(<ss58>)
# then read that channel's inventory book through the index/media (listener-gated):
#   resolve_inventory(addr): principalChannelOf(addr) → channel → walk principals/<aa>/<bb>/<id>.yobj
```

**Set** (signed by the *owning* address — **self-keyed, no sudo**): `metarium.setPrincipalChannel(channel_id)`
writes under the signer only, so no one can point another account's inventory. The channel must already
exist (`Channels::contains_key`, else `ChannelNotFound`); overwriting = inventory migration. Confirm via the
`PrincipalChannelSet(account, channel_id)` event. This is still a signed extrinsic — present the call + the
signing key + effect and get the user's yes (directive 5), even though it touches only the signer's own row.

**Bootstrap onboarding** (empty entry = "not bootstrapped"): create the inventory channel
(`channelAdded`) → write the first principal yObj → `setPrincipalChannel(<that id>)`. For a *fresh* chain,
pre-seed the founder's entry at **genesis** instead (no extrinsic needed) — see the deployment skill,
`references/keys-and-genesis.md`. Conceptual model: `docs/identity-and-inventory.md` §5–6.

## NFT pallet recipes (`nfts`)

`CollectionId`/`ItemId` are auto-incrementing `u32`. Deposits apply on the signed path
(reference chain: collection 10, item 1 in the chain's units, +per-byte metadata) — the sudo/`force_*` path
skips deposits. Pass addresses as plain SS58 (the API wraps as `{Id: addr}`).

Mint and trade an item:
1. **Create a collection** — signed (pays deposit): `nfts.create(admin, config)`; or
   `sudo.sudo(nfts.forceCreate(owner, config))` (no deposit). `config` =
   `{settings, max_supply, mint_settings}`; for a normal everything-on collection,
   `settings = 0` (empty = all enabled). Note the `Created/ForceCreated{collection}` event.
2. **Mint an item** — `nfts.mint(collection, item, mint_to, witness_data)`; `witness_data
   = null` for a simple Issuer mint with no price. Privileged: `sudo.sudo(nfts.forceMint(
   collection, item, mint_to, item_config))`.
3. **Set metadata** — `nfts.setMetadata(collection, item, data)` (`data` ≤ StringLimit=256
   bytes). Collection-level: `nfts.setCollectionMetadata(collection, data)`.
4. **Set an attribute** — `nfts.setAttribute(collection, Some(item), namespace, key, value)`
   (key ≤ 64, value ≤ 256 bytes; namespace usually `CollectionOwner`).
5. **Transfer** — `nfts.transfer(collection, item, dest)`.
6. **List for sale / buy** — owner `nfts.setPrice(collection, item, Some(price), None)`;
   buyer (≠ owner) `nfts.buyItem(collection, item, bid_price)` with `bid_price ≥ price`.
7. **Lock / freeze** — `nfts.lockItemTransfer(collection, item)` (Freezer);
   `nfts.lockItemProperties(collection, item, lock_metadata, lock_attributes)`.
8. **Burn / destroy** — `nfts.burn(collection, item)`;
   `nfts.destroy(collection, witness)` (collection must be empty).

Inspect via storage `nfts.collection(id)`, `nfts.item(collection, item)`,
`nfts.itemMetadataOf(collection, item)`, `nfts.itemPriceOf(collection, item)`, or the
read-only **`NftsApi`** runtime API (`state_call`) — `owner`, `collectionOwner`,
`attribute`, `systemAttribute`, etc. Full surface (all 39 calls, storage, events, errors,
config constants): `pallet-api.md` → "NFT pallet".

## Safety reminders for the playground
- Read before you write: query current state, then submit the extrinsic, then confirm via
  the emitted event.
- Privileged/irreversible calls (`system.setCode`, `sudo.setKey`, `validatorSet.remove…`,
  `nfts.destroy`, anything `force_*`) — confirm intent with the user first.
- Every successful extrinsic emits an event; verify success by the event, not just
  inclusion. A call can be included but fail (check for `ExtrinsicFailed`).
