# Pallet API catalog — metarium + nfts

The on-chain API surface the operator drives. Two pallets: **metarium** (the custom
content/governance pallet) and **nfts** (vendored FRAME `pallet-nfts`). For the paths
*through* these (recipes), see `rpc-playground.md`.

Sources: `templates/parachain/pallets/metarium/src/lib.rs`, `substrate/frame/nfts/src/{lib,types}.rs`,
`substrate/frame/nfts/runtime-api/src/lib.rs` in `MetariumProject/Metarium@main`. Deployed
config constants below are from the reference chain's `templates/solochain/runtime/src/configs/mod.rs`.
(`pallet-metarium` physically lives under `templates/parachain/pallets/` but is a **shared crate the
solochain runtime depends on** — its location does not make Metarium a parachain; the chain is a solochain.)

> **Principal channel (call_index 32) is LIVE** — `PrincipalChannelOf` + `set_principal_channel` + the
> `principal_channels` genesis config are **merged** on `MetariumProject/Metarium@main`. The map was
> introduced as `InventoryChannelOf`/`inventory_channels` in PRs #1 + #2 (2026-06-27) and **renamed to
> `PrincipalChannelOf`/`principal_channels`/`PrincipalChannelSet` in PR #5 (`c8e7594`)** — fork `main`, which
> carries the renamed surface (additive/greenfield, no storage migration). Documented under "Inventory
> resolution" below. See `docs/inventory-preservation-build-plan.md` (Phase 1) and `docs/identity-and-inventory.md`.

> ⚠️ **Version warning.** The metarium pallet has three generations on deployed chains:
> - **v1** (older forks): "Topic"-based, `topic_id: u16`, 22 calls, some calls `Pays::No`.
> - **v3/v4** (pre-2026-07 chains): "Channel"-based, `channel_id: u64`, 29-30 calls, all calls
>   pay fees, adds metadata/custodian-metadata/commit-thread features.
> - **v5** (storage v5; upstream PR #8): adds the per-channel
>   `adhoc_arikuri_allowed` policy (commit+root-only channels), the SINGLE-CALL commit
>   (`channel_custodian_metadata_updated` writes root+commit arikuris ITSELF, post-CAS, so no
>   lock is needed on a commit+root-only channel), and calls 33/34. Migration materializes the
>   flag `true` on every pre-v5 channel — a v5 chain still accepts the v3-era 4-call client.
> - **v6** (storage v6, spec 105; upstream PR #9 — live on acme testnet 2026-07-11): replaces
>   the v5 bool with the `ChannelCommitPolicy` struct — `granularity:
>   Minimal|Content|Detailed|AdHoc` + `authorized_committer: Option<AccountId>` +
>   `max_anchor_lag: Option<u32>` — set atomically via call 35 (`channel_commit_policy_set`,
>   custodian/configurator-gated). Dispatch: `Minimal` = call 23 only (24+34 rejected);
>   `Content`/`Detailed` = batch-only (24 rejected, 34 admitted — the tiers differ only in the
>   declared, verifier-checked promise); `AdHoc` = legacy, everything admitted. The committer
>   guard on calls 23/34/20 is STRICT — even the custodian bounces (`NotAuthorizedCommitter`)
>   until it reassigns via call 35. Call 33 survives as a shim (`false→Minimal`, `true→AdHoc`);
>   both setters emit `ChannelCommitPolicySet(channel_id, granularity, committer, lag)`.
>   Migration: `false→Minimal`, `true→AdHoc`, committer/lag `None` — dispatch bit-identical for
>   existing channels. Design: `docs/channel-commit-policy.md`.
>
> The deployed chain's API is whatever generation it was *built from*. The reference chain's runtime
> wires `pallet_metarium` at index 11; confirm the generation (call names: `channelAdded`
> = v3, `topicAdded` = v1) before relying on specific calls. Get the live truth from
> `state_getMetadata` / Polkadot-JS metadata if in doubt.
>
> Neither pallet exposes a JSON-RPC `#[rpc]` trait. metarium has **no runtime API**; nfts
> has the read-only `NftsApi` runtime API (end of file).

---

## Metarium pallet (v5, `api.tx.metarium.*` / `api.query.metarium.*`)

### Deployed Config constants (reference chain)
`MaxIPAddressLength=64`, `MaxSSHPubKeyLength=1024`, `MaxChannelsPerNode=128`,
`MaxActantsPerChannel=1024`, `MaxListenersPerChannel=1024`, `MaxKuriLength=128`,
`MaxCommitSize=1_073_741_824` (1 GiB — bounds the commit_size BYTE scalar, not a batch),
`MaxArikurisToTransfer=1024`, `MaxArikurisPerCommit=2048` (v5 — max arikuris in ONE
`…updated_with_arikuris` batch; a chain-capacity bound, never a cap on what a channel can commit),
`MaxCustodianMetadataHistoryLength=1024`. Type aliases: `Kuri = BoundedVec<u8, MaxKuriLength>`,
`Kuris = BoundedVec<Kuri, MaxArikurisToTransfer>`, `BlockNumberFor<T> = u32`, `T::Hash = H256`.

### Dispatchables
Origin: **Root** = `ensure_root` → wrap in `sudo.sudo(...)`. **Signed** = a signed account
(role checks noted).

| idx | call | params (name: type) | origin | does |
|----|----|----|----|----|
| 0 | `force_add_node_to_scribe_set` | `node: AccountId` | Root | add account to scribe-set |
| 1 | `force_remove_node_from_scribe_set` | `node: AccountId` | Root | remove from scribe-set |
| 2 | `node_updated` | `ssh_pub_key: Vec<u8>, ip_address: Vec<u8>` | Signed (scribe) | caller sets own NodeInfo |
| 3 | `force_update_node` | `node, ssh_pub_key, ip_address` | Root | root sets a node's NodeInfo |
| 4 | `force_add_node_to_custodian_set` | `custodian: AccountId` | Root | promote scribe → custodian |
| 5 | `force_remove_node_from_custodian_set` | `custodian: AccountId` | Root | remove from custodian-set |
| 6 | `channel_added` | `configurator: AccountId` | Signed (scribe+custodian) | create channel; id = TotalChannels+1; caller = custodian & maker |
| 7 | `channel_configurator_updated` | `channel_id: u64, new_configurator: AccountId` | Signed (custodian) | change configurator |
| 8 | `force_unarchive_channel` | `channel_id: u64` | Root | un-archive a channel |
| 9 | `channel_transfer_acceptance_toggled` | `channel_id: u64, toggle_value: bool` | Signed (scribe+custodian) | recipient opts in/out of a transfer |
| 10 | `channel_transferred` | `channel_id: u64, new_custodian: AccountId` | Signed (custodian) | transfer custody (recipient must have accepted) |
| 11 | `channel_archived` | `channel_id: u64` | Signed (custodian) | archive a channel |
| 12 | `channel_pause_toggled` | `channel_id: u64, toggle_value: bool` | Signed (configurator) | pause/unpause (read-only) |
| 13 | `node_added_to_channel_actant_set` | `channel_id: u64, actant_node: AccountId` | Signed (configurator) | authorize a writer |
| 14 | `node_removed_from_channel_actant_set` | `channel_id: u64, actant_node: AccountId` | Signed (configurator) | remove a writer |
| 15 | `node_added_to_channel_listener_set` | `channel_id: u64, listener: AccountId` | Signed (configurator) | authorize a reader |
| 16 | `node_removed_from_channel_listener_set` | `channel_id: u64, listener: AccountId` | Signed (configurator) | remove a reader |
| 17 | `channel_maker_updated` | `channel_id: u64, new_maker: AccountId` | Signed (maker) | change metadata-maker |
| 18 | `channel_metadata_updated` | `channel_id: u64, kuri: Vec<u8>` | Signed (maker) | set channel metadata to an existing arikuri |
| 19 | `channel_functional_metadata_updated` | `channel_id: u64, kuri: Vec<u8>` | Signed (custodian OR configurator) | set functional_metadata |
| 20 | `channel_custodian_metadata_commit_thread_lock_requested` | `channel_id: u64` | Signed (actant) | lock the commit thread to caller |
| 21 | `channel_custodian_metadata_commit_thread_lock_release_requested` | `channel_id: u64` | Signed (lock holder) | release own lock |
| 22 | `force_release_channel_custodian_metadata_commit_thread_lock` | `channel_id: u64, node: AccountId` | Root | force-release a lock |
| 23 | `channel_custodian_metadata_updated` | `channel_id, from_kuri, to_kuri, commit_kuri: Vec<u8>, commit_transaction_hash: Hash, commit_block_number: u32, commit_size: u64, release_lock: bool` | Signed (custodian/actant; lock required ONLY on `adhoc_arikuri_allowed=true` channels) | commit new custodian metadata. **v5: writes `to_kuri`+`commit_kuri` as arikuris ITSELF, idempotently, after the `from_kuri` CAS** — on a commit+root-only channel this ONE call is the whole commit (no lock; the CAS is the mutex). Empty `to_kuri`/`commit_kuri` → `EmptyKuriRejected` (`from_kuri=""` = first-anchor sentinel) |
| 24 | `arikuri_added` | `kuri: Vec<u8>, channel_id: u64` | Signed (actant) | add content hash (channel un-paused & un-archived). **v5: rejected `AdHocArikuriRejected` when `adhoc_arikuri_allowed=false`** |
| 25 | `arikuri_deleted` | `kuri: Vec<u8>, channel_id: u64` | Signed (configurator) | soft-delete an arikuri |
| 26 | `arikuri_transfers_accepted` | `kuris: Kuris, from_channel_id: u64, to_channel_id: u64` | Signed (configurator of `to`) | accept a batch for transfer in |
| 27 | `arikuris_transferred` | `kuris: Kuris, from_channel_id, to_channel_id` | Signed (configurator of `from`) | move accepted kuris between channels |
| 28 | `force_update_arikuri` | `kuri: Vec<u8>, channel_id: u64, deleted: bool` | Root | overwrite an arikuri's deleted flag |
| 32 | `set_principal_channel` | `channel_id: u64` | Signed (any) | **self-keyed** — sets `PrincipalChannelOf[signer] = channel_id`; guard `ensure!(Channels::contains_key, ChannelNotFound)`; overwrite = inventory migration; emits `PrincipalChannelSet(account, channel_id)` |
| 33 | `channel_adhoc_arikuri_policy_set` | `channel_id: u64, allowed: bool` | Signed (custodian OR configurator — an ACTANT can NOT flip it) | **v5**: set the channel's ad-hoc-arikuri policy. `false` = COMMIT+ROOT-ONLY: calls 24/34 rejected; the only arikuris that enter are the root+commit written by call 23 itself → the from_kuri CAS is the sole write serializer (no lock). Emits `ChannelAdhocArikuriPolicySet(channel_id, allowed)` |
| 34 | `channel_custodian_metadata_updated_with_arikuris` | call-23 params + `arikuris: Vec<Vec<u8>>` (≤ `MaxArikurisPerCommit`) | Signed (custodian/actant; NO lock needed — CAS serializes; only the signer's OWN lock is released) | **v5 batch commit**: lands `arikuris` + `to_kuri` + `commit_kuri` + the CAS'd root advance atomically in ONE extrinsic. v5: only on `adhoc_arikuri_allowed=true` channels; v6: on every tier except `Minimal`. Per-kuri writes idempotent (overlap with standalone-filed = no-op); a stale `from_kuri` lands NOTHING. Declared weight scales with actual batch length |
| 35 | `channel_commit_policy_set` | `channel_id: u64, granularity: Granularity, authorized_committer: Option<AccountId>, max_anchor_lag: Option<u32>` | Signed (custodian OR configurator — the call-33 gate exactly; an ACTANT can NOT set it) | **v6**: set the channel's whole `ChannelCommitPolicy` atomically. Granularity dispatch: `Minimal` = call 23 only; `Content`/`Detailed` = batch-only (24 rejected); `AdHoc` = legacy. A set `authorized_committer` gates calls 23/34/20 STRICTLY (even the custodian bounces `NotAuthorizedCommitter` until reassigned here). `max_anchor_lag` (blocks) is watcher-alarmed, never dispatch-enforced. Emits `ChannelCommitPolicySet(channel_id, granularity, committer, lag)` (call 33 emits the same event) |

### Storage (`api.query.metarium.*`)
| storage | kind | key(s) | value |
|----|----|----|----|
| `ScribeSetMap` | Map | AccountId | bool (is scribe) |
| `CustodianSetMap` | Map | AccountId | bool (is custodian) |
| `NodeInfoMap` | Map | AccountId | `Option<NodeInfo{ssh_pub_key, ip_address}>` |
| `ChannelsPerListenerMap` | Map | AccountId | `BoundedVec<u64>` channels listened to |
| `TotalChannels` | Value | — | `Option<u64>` last-issued id |
| `Channels` | Map | u64 | `Option<ChannelInfo>` |
| `ChannelCustodianMetadataCommitThreads` | Map | u64 | `Option<…CommitThreadInfo>` |
| `ChannelTransferAccepted` | DoubleMap | u64, AccountId | bool |
| `TotalArikuris` | Map | u64 | u64 count |
| `Arikuris` | DoubleMap | u64, Kuri | `Option<ArikuriInfo{kuri, channel_id, deleted}>` |
| `ArikuriTransferAccepted` | DoubleMap | u64, Kuri | bool |
| **`PrincipalChannelOf`** *(LIVE — renamed in PR #5)* | Map (Blake2_128Concat) | AccountId | `Option<u64>` — the address's inventory channel (getter `principal_channel_of`) |

`ChannelInfo`: `block_number, custodian, configurator, id, paused, archived, actants[],
listeners[], maker, metadata: Option<Kuri>, historical_custodian_metadata[],
custodian_metadata: Option<Kuri>, functional_metadata: Option<Kuri>,
commit_policy: ChannelCommitPolicy` (v6; was `adhoc_arikuri_allowed: bool` on v5).
`ChannelCommitPolicy`: `granularity: Minimal|Content|Detailed|AdHoc` (migrated `false→Minimal`,
`true→AdHoc`; manual Default = `AdHoc` so a derived default can never silently restrict),
`authorized_committer: Option<AccountId>` (`None` = every-actant; `Some` = protected-branch,
STRICT), `max_anchor_lag: Option<u32>` (blocks; alarm-enforced only). The mnem-archivist client
reads it via `channel_commit_policy()`; `channel_adhoc_arikuri_allowed()` derives
`granularity != Minimal` for v5-era callers.

### Inventory resolution (LIVE — renamed to `PrincipalChannelOf` in PR #5, additive/greenfield)

`PrincipalChannelOf: StorageMap<_, Blake2_128Concat, AccountId, u64>` (getter `principal_channel_of`) maps
an **address → the channel id holding that operator's infrastructure-inventory book**. It is the SOLE
inventory-resolution mechanism; absent entry = inventory not bootstrapped.

- **`set_principal_channel(channel_id)`** (`#[pallet::call_index(32)]`, Signed): **self-keyed** — writes
  under the *signer* (`PrincipalChannelOf[signer] = channel_id`), so no account can set or hijack another's
  pointer. Guarded by `ensure!(Channels::contains_key(channel_id), ChannelNotFound)`. **Overwrite = inventory
  migration** (O(1)). Emits `PrincipalChannelSet(account, channel_id)`.
- **Genesis** — `GenesisConfig { principal_channels: Vec<(AccountId, u64)> }` + `genesis_build` pre-seed
  pointers at genesis (e.g. the founder's), so federation needs **no runtime upgrade** to resolve a new
  operator. **Bake the map into the template from genesis** — see the deployment skill,
  `references/keys-and-genesis.md` + `references/runtime-wiring.md` §6.

**Address → inventory resolution pattern** (the operator-facing read; mirrors `find_principal`):

```
resolve_inventory(addr):
  ch = metarium.principalChannelOf(addr)          # one O(1) keyed map read; None ⇒ not bootstrapped
  if ch is None: → run onboarding (create channel, write first principal yObj, set_principal_channel)
  → read the inventory book served on channel `ch` via the index/media (listener-gated)
  → walk principals/<aa>/<bb>/<id>.yobj  (verify co-signatures)  # find_principal
```

O(1) keyed read, mirrors `NodeInfoMap`; **no purpose tag, no directory, no channel-1 convention** (channel-1
is just the id the founder's inventory channel got — recorded in the map like everyone else's, never
hardcoded). Resolution is independent of channel count; "list all inventory channels" is an off-chain
indexer job over the map's (tiny, O(operators)) value set, never an on-chain enumeration. See
`docs/identity-and-inventory.md` §5–6 and `references/rpc-playground.md` → "Inventory resolution".

### Events
`NodeUpdated`, `NodeAddedToScribeSet`, `NodeRemovedFromScribeSet`, `NodeAddedToCustodianSet`,
`NodeRemovedFromCustodianSet`, `ChannelCreated(u64)`, `ChannelMakerUpdated`,
`ChannelConfiguratorUpdated`, `NodeAddedToChannelActantSet`, `NodeRemovedFromChannelActantSet`,
`NodeAddedToChannelListenerSet`, `NodeRemovedFromChannelListenerSet`, `ChannelPaused`,
`ChannelUnpaused`, `ChannelArchived`, `ChannelUnarchived`, `ChannelTransferAccepted`,
`ChannelTransferRejected`, `ChannelTransferred`, `ChannelMetadataUpdated`,
`ChannelCustodianMetadataUpdated`, `ChannelFunctionalMetadataUpdated`,
`ChannelCustodianMetadataCommitThreadLockRequested`/`…Released`, `ArikuriCreated` (also
emitted per kuri the v5 commit calls write themselves — indexers keep working),
`ChannelAdhocArikuriPolicySet(u64, bool)` (v5),
`ArikuriDeleted`, `ArikuriUpdatedByRoot`, `ArikuriTransferAccepted`, `ArikurisTransferred`,
`PrincipalChannelSet(account, channel_id)`.

### Errors (selected)
`InvalidNode`, `CallForbidden` (403), `ChannelNotFound` (also guards `set_principal_channel`),
`MaxKuriLengthExceeded`,
`MaxChannelsExceeded`, `ArikuriNotFound`, `ArikuriAlreadyAdded`, `ArikuriAlreadyDeleted`,
`ChannelAlreadyArchived`/`Paused`, `MaxActantsPerChannelExceeded`,
`MaxListenersPerChannelExceeded`, `NodeAlreadyExistsInChannel{Actant,Listener}Set` (+ the
`…DoesNotExist…` variants), `…CommitThreadAlreadyLocked` / `…NotLockedByNode`,
`ArikuriTransferNotAccepted`, `MaxTransferableArikurisLimitExceeded`. **v5:**
`AdHocArikuriRejected` (the channel is commit+root-only — calls 24/34 refused),
`MaxArikurisPerCommitExceeded` (batch too large — the mnem client SPLITS into k chained call-34
commits, the last carrying the final root: split-don't-lock, `Stack._split_commit_root`),
`EmptyKuriRejected` (a commit's own kuri is empty; only `from_kuri` may be — the first-anchor
sentinel).

---

## NFT pallet (`pallet-nfts`, `api.tx.nfts.*` / `api.query.nfts.*`)

### Deployed Config (reference chain)
`CollectionId = ItemId = u32`; `CollectionDeposit=10 MAI`, `ItemDeposit=1 MAI`,
`MetadataDepositBase = AttributeDepositBase = 10 mMAI`, `DepositPerByte=1 µMAI`;
`StringLimit=256`, `KeyLimit=64`, `ValueLimit=256`, `ApprovalsLimit=20`,
`ItemAttributesApprovalsLimit=30`, `MaxTips=10`, `MaxAttributesPerCall=10`,
`MaxDeadlineDuration=12*30 days`; `Features = all_enabled`; `CreateOrigin = EnsureSigned`,
`ForceOrigin = EnsureRoot`. Query live values via `api.consts.nfts.*`.

### Key types
`CollectionConfig { settings: CollectionSettings, max_supply: Option<u32>, mint_settings: MintSettings }`.
`MintSettings { mint_type: MintType, price: Option<Balance>, start_block, end_block, default_item_settings: ItemSettings }`.
`MintType = Issuer | Public | HolderOf(CollectionId)`. `ItemConfig { settings: ItemSettings }`.
`AttributeNamespace = Pallet | CollectionOwner | ItemOwner | Account(AccountId)`.
Bitflag settings encode the **disabled** flags — empty (`0`) = all enabled. `CollectionSetting`:
`TransferableItems, UnlockedMetadata, UnlockedAttributes, UnlockedMaxSupply, DepositRequired`.
`ItemSetting`: `Transferable, UnlockedMetadata, UnlockedAttributes`. `PalletFeature`:
`Trading, Attributes, Approvals, Swaps`. Addresses are `MultiAddress` (pass SS58; API wraps `{Id}`).

### Dispatchables (call_index → name). Force = ForceOrigin (`sudo.sudo`).
| idx | call | params |
|----|----|----|
| 0 | `create` | `admin: MultiAddress, config: CollectionConfig` (signed, pays deposit) |
| 1 | `force_create` | `owner: MultiAddress, config` (**Force**) |
| 2 | `destroy` | `collection, witness: DestroyWitness` (Force/owner; must be empty) |
| 3 | `mint` | `collection, item, mint_to: MultiAddress, witness_data: Option<MintWitness>` |
| 4 | `force_mint` | `collection, item, mint_to, item_config` (Force/Issuer) |
| 5 | `burn` | `collection, item` (Force/owner) |
| 6 | `transfer` | `collection, item, dest: MultiAddress` |
| 7 | `redeposit` | `collection, items: Vec<ItemId>` |
| 8 / 9 | `lock_item_transfer` / `unlock_item_transfer` | `collection, item` (Freezer) |
| 10 | `lock_collection` | `collection, lock_settings: CollectionSettings` (owner; one-way) |
| 11 | `transfer_ownership` | `collection, new_owner` (new owner must `set_accept_ownership` first) |
| 12 | `set_team` | `collection, issuer/admin/freezer: Option<MultiAddress>` |
| 13 | `force_collection_owner` | `collection, owner` (**Force**) |
| 14 | `force_collection_config` | `collection, config` (**Force**) |
| 15–17 | `approve_transfer` / `cancel_approval` / `clear_all_transfer_approvals` | `collection, item, [delegate, [deadline]]` |
| 18 | `lock_item_properties` | `collection, item, lock_metadata: bool, lock_attributes: bool` |
| 19 | `set_attribute` | `collection, maybe_item: Option<ItemId>, namespace, key, value` |
| 20 | `force_set_attribute` | `set_as: Option<AccountId>, collection, maybe_item, namespace, key, value` (**Force**) |
| 21 | `clear_attribute` | `collection, maybe_item, namespace, key` |
| 22 / 23 | `approve_item_attributes` / `cancel_item_attributes_approval` | `collection, item, delegate, [witness]` |
| 24 / 25 | `set_metadata` / `clear_metadata` | `collection, item, [data]` (Force/Admin) |
| 26 / 27 | `set_collection_metadata` / `clear_collection_metadata` | `collection, [data]` (Force/Admin) |
| 28 | `set_accept_ownership` | `maybe_collection: Option<CollectionId>` |
| 29 | `set_collection_max_supply` | `collection, max_supply: u32` |
| 30 | `update_mint_settings` | `collection, mint_settings` |
| 31 | `set_price` | `collection, item, price: Option<ItemPrice>, whitelisted_buyer: Option<MultiAddress>` |
| 32 | `buy_item` | `collection, item, bid_price: ItemPrice` |
| 33 | `pay_tips` | `tips: BoundedVec<ItemTip>` |
| 34–36 | `create_swap` / `cancel_swap` / `claim_swap` | swap offers between items |
| 37 / 38 | `mint_pre_signed` / `set_attributes_pre_signed` | offchain-signed mint/attrs |

### Storage (`api.query.nfts.*`)
`Collection(CollectionId)→CollectionDetails`, `Item(CollectionId,ItemId)→ItemDetails{owner,approvals,deposit}`,
`CollectionConfigOf`, `ItemConfigOf`, `CollectionMetadataOf`, `ItemMetadataOf`,
`Attribute((collection,Option<item>,namespace,key))→(value,deposit)`,
`ItemPriceOf(collection,item)→(price, Option<whitelisted_buyer>)`,
`CollectionRoleOf(collection,account)→roles`, `Account((account,collection,item))` and
`CollectionAccount(account,collection)` for enumeration, `NextCollectionId`,
`OwnershipAcceptance`, `PendingSwapOf`, `ItemAttributesApprovalsOf`.

### Events (struct-style)
`Created{collection,creator,owner}`, `ForceCreated`, `Destroyed`, `Issued{collection,item,owner}`,
`Transferred{collection,item,from,to}`, `Burned`, `ItemTransferLocked`/`Unlocked`,
`ItemPropertiesLocked`, `CollectionLocked`, `OwnerChanged`, `TeamChanged`, `TransferApproved`,
`ApprovalCancelled`, `AllApprovalsCancelled`, `CollectionConfigChanged`,
`Collection/ItemMetadataSet`/`Cleared`, `Redeposited`, `AttributeSet`/`Cleared`,
`ItemAttributesApprovalAdded`/`Removed`, `OwnershipAcceptanceChanged`, `CollectionMaxSupplySet`,
`CollectionMintSettingsUpdated`, `NextCollectionIdIncremented`, `ItemPriceSet`/`Removed`,
`ItemBought{collection,item,price,seller,buyer}`, `TipSent`, `SwapCreated`/`Cancelled`/`Claimed`,
`PreSignedAttributesSet`, `PalletAttributeSet`.

### Errors (selected)
`NoPermission, UnknownCollection, UnknownItem, AlreadyExists, WrongOwner, BadWitness,
ItemsNonTransferable, ItemLocked, Locked{Item,Collection}{Metadata,Attributes}, MaxSupplyReached,
MaxSupplyLocked, NotForSale, BidTooLow, ReachedApprovalLimit, DeadlineExpired, MethodDisabled,
WrongSetting, MintNotStarted, MintEnded, CollectionNotEmpty, WitnessRequired, WrongNamespace`.

### Runtime API — `NftsApi` (read-only via `state_call` / `api.call.nftsApi.*`)
```
owner(collection, item) -> Option<AccountId>
collection_owner(collection) -> Option<AccountId>
attribute(collection, item, key: Vec<u8>) -> Option<Vec<u8>>
custom_attribute(account, collection, item, key) -> Option<Vec<u8>>
system_attribute(collection, item: Option<ItemId>, key) -> Option<Vec<u8>>
collection_attribute(collection, key) -> Option<Vec<u8>>
```
Available only if the runtime `impl_runtime_apis!` includes `NftsApi` (the reference chain wires nfts
at index 10 — confirm the runtime-api impl is present before relying on it).

---

## Validator-set + session + sudo (chain governance)
- `validatorSet.addValidator` / `removeValidator` — Root (`AddRemoveOrigin = EnsureRoot`); `MinValidators=1`,
  `MaxValidators=32`. Query `validatorSet.validators` / `session.validators`. **The call param is `who`**
  (the `AccountId`) — `compose_call("ValidatorSet", "add_validator", {"who": <account>})`. NOT `account`
  /`validator_id` (a wrong param name fails at compose time — and if it's call #3 of a signed batch, calls
  #1–2 already landed; see directive 3a / dry-compose the whole batch first).
  **Activation lag:** a newly-added validator's AURA *and* GRANDPA keys activate **together at the next
  session rotation** (`pallet-session` rotates the whole authority set; `Session.QueuedKeys` → active after
  ~1–2 sessions / `Period` blocks) — it does NOT vote in GRANDPA ahead of authoring AURA. Finality keeps
  advancing in the meantime simply because the **existing** authority set is unaffected and keeps finalizing
  — don't read that as the new validator voting early. Don't mistake "not authoring yet" for "broken"; check
  `Session.QueuedKeys` + `Aura.Authorities` for when it actually goes live.
- `session.setKeys(keys, proof)` — a validator registers its session keys (after
  `author_rotateKeys`). `session.purgeKeys()` to clear.
- `sudo.sudo(call)` / `sudo.setKey(new)` / `sudo.sudoUncheckedWeight(call, weight)`.
- `balances.forceSetBalance(who, new_free)` (Root) — grow supply; `balances.transferKeepAlive`
  for ordinary transfers.
- `system.setCode(wasm)` (Root) — forkless runtime upgrade (bump `spec_version` first).
