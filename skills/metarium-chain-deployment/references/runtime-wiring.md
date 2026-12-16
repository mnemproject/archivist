# Runtime wiring

How to turn the stock `templates/solochain` into the metarium chain runtime. All
paths are relative to the monorepo root. The solochain uses the modern
`#[frame_support::runtime]` macro and the `configs/` + `genesis_config_presets.rs`
layout.

## 0. Confirm the layout
- `templates/solochain` uses the **root** workspace (no nested `[workspace]`).
- Root `Cargo.toml` already lists `templates/parachain/pallets/metarium` as a member
  and has `[workspace.dependencies]` aliases for `pallet-nfts`, `pallet-session`,
  `pallet-aura`, `pallet-balances`, etc.
- The metarium pallet's `Cargo.toml` deps are only `frame-support`/`frame-system`/
  `codec`/`scale-info` → portable as-is.

## 1. Vendor the validator-set pallet
Copy `assets/validator-set-pallet/` to
`templates/solochain/pallets/validator-set/`. It is a minimal pallet that owns the
active validator set and implements `pallet_session::SessionManager`, with
sudo-gated `add_validator` / `remove_validator`. Writing it yourself (vs. pulling
gautamdhameja/substrate-validator-set) avoids dependency-version conflicts with a
bleeding-edge vendored substrate.

## 2. Root `Cargo.toml`
Add the workspace member:
```toml
members = [
  # …
  "templates/solochain/pallets/validator-set",
]
```
Add dependency aliases (alphabetical):
```toml
pallet-metarium = { path = "templates/parachain/pallets/metarium", default-features = false }
pallet-validator-set = { path = "templates/solochain/pallets/validator-set", default-features = false }
```

## 3. `templates/solochain/runtime/Cargo.toml`
Add to `[dependencies]`:
```toml
pallet-metarium = { workspace = true }
pallet-nfts = { workspace = true }
pallet-session = { workspace = true }
pallet-validator-set = { workspace = true }
```
Add `…/std`, `…/runtime-benchmarks`, and `…/try-runtime` entries for all four to
the matching `[features]` lists. **Verify each pallet actually has the feature**
before referencing it (`grep -A0 '^runtime-benchmarks =' substrate/frame/<p>/Cargo.toml`)
— referencing a non-existent feature is a hard error. (nfts, session, metarium all
have std/runtime-benchmarks/try-runtime.)

## 4. `runtime/src/lib.rs`
- Set the identity:
  ```rust
  spec_name: alloc::borrow::Cow::Borrowed("<chain>"),
  impl_name: alloc::borrow::Cow::Borrowed("<chain>"),
  ```
- `SessionKeys` already declares `{ aura, grandpa }` via `impl_opaque_keys!` — reuse it.
- Register the pallets in `#[frame_support::runtime] mod runtime`. **Order matters:**
  declare `ValidatorSet` before `Session` so its genesis (initial validators) builds
  before Session reads it.
  ```rust
  #[runtime::pallet_index(8)]
  pub type ValidatorSet = pallet_validator_set;
  #[runtime::pallet_index(9)]
  pub type Session = pallet_session;
  #[runtime::pallet_index(10)]
  pub type Nfts = pallet_nfts;
  #[runtime::pallet_index(11)]
  pub type Metarium = pallet_metarium;
  ```

## 5. `runtime/src/configs/mod.rs`
Imports to add:
```rust
use frame_system::{EnsureRoot, EnsureSigned};
use pallet_nfts::PalletFeatures;
use sp_runtime::traits::{ConvertInto, One, OpaqueKeys, Verify};
```
Extend the `use super::{…}` list with `SessionKeys, Signature, ValidatorSet, DAYS,
MICRO_UNIT, MILLI_UNIT, UNIT` (whatever your config blocks reference). Do **not**
import `Session` if you don't reference it — unused-import lints can be deny-level.

Config blocks (copy verbatim, tune constants):
```rust
parameter_types! {
    pub const Period: BlockNumber = 100;  // ~10 min at 6s blocks → onboarding latency
    pub const Offset: BlockNumber = 0;
}

impl pallet_session::Config for Runtime {
    type RuntimeEvent = RuntimeEvent;
    type ValidatorId = AccountId;
    type ValidatorIdOf = ConvertInto;
    type ShouldEndSession = pallet_session::PeriodicSessions<Period, Offset>;
    type NextSessionRotation = pallet_session::PeriodicSessions<Period, Offset>;
    type SessionManager = ValidatorSet;
    type SessionHandler = <SessionKeys as OpaqueKeys>::KeyTypeIdProviders;
    type Keys = SessionKeys;
    type DisablingStrategy =
        pallet_session::disabling::UpToLimitWithReEnablingDisablingStrategy;
    type WeightInfo = pallet_session::weights::SubstrateWeight<Runtime>;
    type Currency = Balances;   // recent session pallet holds a key deposit
    type KeyDeposit = ();       // () implements Get<Balance> via a blanket impl
}

impl pallet_validator_set::Config for Runtime {
    type RuntimeEvent = RuntimeEvent;
    type AddRemoveOrigin = EnsureRoot<AccountId>;  // sudo; can become governance later
    type MinValidators = ConstU32<1>;
    type MaxValidators = ConstU32<32>;             // match Aura/Grandpa MaxAuthorities
    type WeightInfo = ();
}
```
For `pallet_nfts::Config`, copy a known-good impl from the **same SDK** — the
cleanest source is `templates/parachain/runtime/src/configs/mod.rs` (same template
family). Define `Nfts*` deposit/limit `parameter_types!` (CollectionDeposit,
ItemDeposit, MetadataDepositBase, AttributeDepositBase, DepositPerByte,
PalletFeatures, MaxDeadlineDuration) and set `OffchainSignature = Signature`,
`OffchainPublic = <Signature as Verify>::Signer`, `BlockNumberProvider = System`,
and `#[cfg(feature="runtime-benchmarks")] type Helper = ();`.

For `pallet_metarium::Config`, all associated types are `Get<u32>` except
`MaxCommitSize: Get<u64>` — wire with `ConstU32<…>` / `ConstU64<…>` directly. The
pallet's `on_runtime_upgrade` migration (`migrate_to_v3`) is safe on a fresh chain
(it guards on `on_chain_storage_version() < 3` and translating an empty map is a
no-op).

Leave `pallet_aura::Config`'s `DisabledValidators = ()` — session integration works
without coupling Aura to the session's disabled set.

## 6. `runtime/src/genesis_config_presets.rs`
Change `testnet_genesis` to take `Vec<(AccountId, AuraId, GrandpaId)>` and build:
```rust
build_struct_json_patch!(RuntimeGenesisConfig {
    balances: BalancesConfig { balances: /* endow */ },
    validator_set: ValidatorSetConfig {
        initial_validators: initial_authorities.iter().map(|x| x.0.clone()).collect(),
    },
    session: SessionConfig {
        keys: initial_authorities.iter().map(|x| {
            (x.0.clone(), x.0.clone(), SessionKeys { aura: x.1.clone(), grandpa: x.2.clone() })
        }).collect(),
    },
    sudo: SudoConfig { key: Some(root) },
})
```
**Omit `aura` and `grandpa`** — session populates their authorities at genesis from
the session keys. The dev/local presets feed keyring accounts (Alice; Alice+Bob);
the *real* genesis is produced by patching the built spec JSON (see
`keys-and-genesis.md`), not by hardcoding keys here.

### Bake the principal-channel map into the template from genesis

`pallet-metarium` exposes `GenesisConfig { principal_channels: Vec<(AccountId, u64)> }` + a `genesis_build`
that writes each `(address, channel_id)` straight into `PrincipalChannelOf` at genesis (**LIVE on
`MetariumProject/Metarium` main — the inventory map from PRs #1+#2 was renamed to
`PrincipalChannelOf`/`principal_channels` in PR #5 (`c8e7594`); fork `main`**). This is what makes
**address → inventory-channel resolution available on every fresh chain with zero runtime upgrade** — a new
operator's inventory resolves the moment their pointer is set, never gated on a forkless `setCode`. Add the
field to the preset so a founder entry can ride genesis:

```rust
build_struct_json_patch!(RuntimeGenesisConfig {
    // …balances / validator_set / session / sudo as above…
    metarium: MetariumConfig {
        principal_channels: /* Vec<(AccountId, u64)> — e.g. vec![(founder, 1)] for a seeded preset */,
    },
})
```

- **The template ships NO live genesis seed.** The dev/local presets leave `principal_channels` empty (or
  seed a *throwaway* dev account only); operators seed their **own** founder entry at bootstrap — in the
  *real* genesis spec patch, not hardcoded here. See `keys-and-genesis.md` → "Pre-seed the founder's
  inventory channel".
- **Genesis writes the pointer, not the channel.** `genesis_build` only populates the map; the founder
  creates the actual channel as their first post-genesis act (`channelAdded`). By the sequential-id rule
  that channel is **id 1**, but nothing hardcodes `1` — it's recorded in the map like everyone else's.
- **Empty entry = "inventory not bootstrapped"** — the runtime signal the operator skill keys onboarding off.

Model + rationale: `docs/identity-and-inventory.md` §5–6 and `docs/inventory-preservation-build-plan.md`
(Phase 1). The signed runtime path (`set_principal_channel`, call_index 32) is in the operator skill,
`references/pallet-api.md`.

No changes are needed to `node/src/service.rs` or `apis.rs` — the `sp_session::SessionKeys`
runtime API (used by `author_rotateKeys`) is already implemented, and Aura/Grandpa
read authorities via their runtime APIs which session keeps current.

## 7. Verify
`cargo build --release -p solochain-template-node`, then run `--dev --tmp` for ~30s.
Healthy output shows both `🏆 Imported #N` and `finalized #M` advancing. Confirm
the live pallets via `state_getMetadata` (the pallet names appear as ASCII in the
metadata bytes — `ValidatorSet`, `Session`, `Nfts`, `Metarium` should all be present).

## 8. Production builds: enable the metadata hash (Ledger / hardware-wallet support)

> **Proposed, NOT merged: MetariumProject/Metarium #15 and #16 are OPEN PRs** (#15
> `feat/ledger-ready-by-default`, #16 `feat/manifest-runtime-version`). When they land, the template's
> `runtime/build.rs` will ALWAYS enable the metadata hash and read the token from the chain manifest
> (`chains/metarium.toml` `[token]`, MAI/12, or `$METARIUM_MANIFEST`; with #16 the manifest also carries
> `spec_name`/`spec_version`), the runtime will export `TOKEN_SYMBOL`/`TOKEN_DECIMALS`, and the node's
> chain-spec properties will use them. **Until then, Metarium `main` still gates
> `.enable_metadata_hash("UNIT", 12)` behind the `metadata-hash` feature in
> `templates/solochain/runtime/build.rs`, so a Ledger-ready build MUST pass `--features metadata-hash`
> (and set the chain's real token, below).** Everything in this section applies to `main` today.
>
> Check a live chain (or a chopsticks fork) with the readiness script, which exists only on the #15
> branch until it merges: `cd templates/solochain/scripts/ledger-ready && npm ci && node ledger-ready.mjs
> wss://<rpc>` → `READY`. (Worked example, 2026-11-23: a chain on spec 106 was NOT READY and its spec
> 107 fixed it.)

The stock `TxExtension` already includes `frame_metadata_hash_extension::CheckMetadataHash`,
but a plain `cargo build --release` compiles the runtime **without** a baked-in metadata
hash. On such a runtime, hardware wallets signing via the **Ledger Polkadot Generic App**
(which only signs `mode: Enabled` with a merkleized-metadata proof) are rejected with
`Unknown: CannotLookup` on *every* transaction — while ordinary software (`mode: Disabled`)
signing works fine, so the gap is invisible until someone plugs in a Ledger.

Any runtime destined for a real chain (one whose users may hold keys on hardware wallets —
e.g. an artist signing an `nft-minting-ceremony`) **must** be built with the `metadata-hash`
feature, and `runtime/build.rs` must name the chain's **real** token:
```rust
// runtime/build.rs — MUST match the chain's registered tokenSymbol/tokenDecimals
.enable_metadata_hash("MAI", 12)   // NOT the template's placeholder "UNIT"
```
```sh
cargo build --release -p <runtime-crate> --features metadata-hash
# or the umbrella production feature:
cargo build --release --features on-chain-release-build
```
The symbol/decimals are part of the hashed metadata, so a mismatch with the chain's
`system_properties` breaks Ledger signing just as surely as omitting the feature.

**Device-free verification** (do this before trusting a chain for a hardware-wallet
ceremony, and re-run after any runtime upgrade — the hash changes with the metadata): sign
a `system.remark` with a throwaway key using `{ mode: 1, metadataHash }` (hash from the
chain's metadata v15 via `@polkadot-api/merkleize-metadata`) and dry-run it through
`TaggedTransactionQueue_validate_transaction`. `Invalid: Payment` = the hash was accepted
(the throwaway account merely has no funds) → Ledger-ready. `Unknown: CannotLookup` = built
without the feature → not ready. If a live chain is already deployed without it, fix via a
`spec_version`-bumped runtime upgrade (`metarium-chain-operator` → `references/runtime-upgrade.md`).
