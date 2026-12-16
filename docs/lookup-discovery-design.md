# Lookup & Discovery — cold-start walkthrough, holes, and the chain draft

Tracing the system from the coldest start — **a user holding only a substrate address** — to reading a
file, to surface every gap before we change the chain. Then the additive pallet draft + client reads.

## Cold-start walkthrough

**0. The user has an address** (a substrate keypair). They may also be a **principal** — a YIP-0004
self-signed multi-key identity that *claims* this address (and possibly others).

**1. Connect to the chain.** The client dials a chain RPC. The RPC endpoint is **out-of-band** (config /
a known node), and the **genesis hash identifies the chain** — this is the root of trust. (Not a hole:
knowing a chain's RPC is inherent, like any blockchain.)

**2. address → my books.** Query the membership reverse index for `(address, *)` → the channels this
address is an actant/listener on. A *user* = a principal = several addresses, so "my books" = the union
over the principal's keys. *(Needs the scalable membership index — hole #2 / draft below.)*

**3. book ↔ channel.** A book is referenced by **bookUUID** (the `mnem://<book>/…` identity); resolve
`bookUUID → channel` to read on-chain state. And the reverse — `channel → bookUUID` — to *display* the
book list from step 2 (which yields channel ids). *(Needs the bookUUID binding — hole #1 / draft below.)*

**4. channel → state.** Read the channel: `custodian_metadata` (root_kuri), `listeners`/`actants`
(the ACL), `functional_metadata` (the host inventory yObj — fetched later, not needed to bootstrap).

**5. resolve path → kuri.** Walk the tree from `root_kuri`: fetch the root folder yObj, descend to the
leaf. The local lookup-path index is a **rebuildable cache** — a *fresh* reader has none, so resolution
**is** a fetch-walk: fetch folder yObjs **by kuri** from a host, parse, descend. *(Requires serve-by-kuri
— hole #3.)*

**6. discover a host.** `candidate_hosts(channel)` = actants ∪ listeners with a published IP
(`NodeInfoMap`), tried in **reach-tier order** (self cache → LAN/mDNS → public). Pure chain reads.

**7. fetch + verify + cache.** Fetch the sealed bytes for each kuri from a host, **re-hash to verify**
(content-addressed → any host's copy is interchangeable), and **write-through to the local cache**. A
host lacking the bytes is a miss → try the next. *(Cross-node fetch auth — hole #4.)*

**8. decrypt.** Unseal with the **content key** (the read boundary), which the reader holds because it was
**keywrapped to their key** when granted read. *(Key distribution — hole #5.)*

## Holes found

1. **channel → bookUUID (display).** Step 2 yields channel ids (`u64`); to show a book list you need
   `channel → bookUUID`. **Fix:** store `book_uuid` on the channel (a field), set at create.

2. **address → books at scale.** `ChannelsPerListenerMap` is a **`BoundedVec` per address** — it *caps*
   books-per-user and doesn't scale, and there's **no actant reverse index** at all. **Fix:** an iterable
   `StorageDoubleMap<(AccountId, channel) → Role>`, listed by off-chain prefix iteration (paginated).

3. **cold resolution needs serve-by-kuri.** A fresh reader rebuilds `path→kuri` by walking the tree
   fetched **by kuri** from a host. The gateway today serves by *path* (resolve via its own index). **Fix:**
   the gateway must serve a literal kuri (`mnem://<book>/objects/<kuri>`) directly, and resolution becomes
   a recursive fetch-walk over (cached-or-fetched) folder yObjs. The index/projection stays a cache.

4. **cross-node fetch auth (the big one).** The capability is a **shared-HMAC** token — fine *within* one
   deployment (the index mints, its media server verifies, same key). It does **not** work cross-node /
   cross-operator (different key). **Fix:** cross-node, the reader **signs the request with its substrate
   key**; the host verifies the signature **and checks the on-chain listener set** — the **chain is the
   shared trust anchor**, no shared secret. Sealed bytes remain defense-in-depth (a bypass yields
   ciphertext). Keep HMAC capabilities for the fast intra-deployment path.

5. **content-key distribution.** A new listener needs the content key **wrapped to their key** to decrypt
   — but where is the wrapped key published so they can fetch it? **Fix:** store per-listener wrapped
   content keys (a key-grant: `listener → sealed(content_key)`), either in the channel's metadata or a
   key-grant yObj referenced from it, so a listener fetches + unwraps their copy. (Eval-2 did the keywrap
   in-process; this gives the wrapped keys a discoverable home.)

6. **principal discovery from an address.** To go *address → principal* (the user's identity + other
   keys) you need `address → principal yObj`. **Fix:** the principal-registry indexes it; cross-deployment,
   publish the principal yObj in a known place (a meta/principal channel) or an on-chain `address →
   principal` hint. The principal yObj is self-signed by the key → the binding is verifiable.

7. **latest-content availability (accepted).** A just-written commit lives only on the (possibly offline)
   writer until it syncs → a brief window where the latest isn't fetchable elsewhere. Mitigated by the
   Replicator + always-on listener-hosts. Eventual availability; not a correctness hole.

## Chain draft (additive runtime upgrade — no re-key migration)

**A. bookUUID binding (hole #1) — BUILT (pallet `feat/chain-layer-upgrades`, commit b629dfe):**
```
// storage (TWO additive maps — NOT a ChannelInfo field, so NO storage migration)
BookUuidToChannel: StorageMap<BoundedVec<u8>, u64>    // book -> channel (forward resolve)
ChannelBookUuid:   StorageMap<u64, BoundedVec<u8>>    // channel -> book (display)
// extrinsic: channel_book_uuid_set(channel_id, book_uuid)  [call_index 31] — a SEPARATE extrinsic, not a
//   channel_added signature change, so it's non-breaking and binds pre-upgrade channels too. Bind-once in
//   both directions (ChannelBookUuidAlreadySet / BookUuidAlreadyBound); configurator or custodian, a scribe.
```
Channel id stays `u64` (efficient internal key); bookUUID is the public identity. `mnem://<book>/…` then
resolves on-chain via `BookUuidToChannel` on any chain that holds the book — no off-chain map, no
re-keying of `Channels`/`Arikuris`/etc. (Chose two maps over a struct field to stay additive — no
`ChannelInfo` encoding change, no migration.) Client reads: `channel_for_book` / `book_uuid_of`.

**B. membership reverse index at scale (hole #2) — BUILT (commits f13b1b5 + 96638aa):**
```
ChannelMembership: StorageDoubleMap<AccountId, u64 (channel), u8 role-bitmask, ValueQuery>
// role flags: ROLE_CUSTODIAN|CONFIGURATOR|MAKER|ACTANT|LISTENER (an account can hold several in one channel)
// populate forward: channel_added (custodian|maker + configurator) + node_added/removed_to_channel_
//   {actant,listener}_set; membership_remove drops the entry when the last role clears.
// backfill: migrate_to_v4 (STORAGE_VERSION 3→4) seeds it from existing Channels for pre-upgrade channels.
```
`books_for_address` = off-chain `query_map` over the `(address, *)` prefix, **paginated** — unbounded,
scales to many books, no giant value, no on-chain iteration. Covers actant + listener (replaces the
bounded `ChannelsPerListenerMap`) + custodian/configurator/maker.

Both C1 + C2 are **additive** (new storage; C1 = a separate extrinsic, C2 = forward-populate + a v4
backfill) — drafted + unit-tested locally (`cargo test -p pallet-metarium` = 143). **Applying = the forkless
runtime-upgrade path (build the runtime on the mnem-build VM + sudo `setCode`) — ATTENDED + billable, the
chain skills' domain; NOT done unattended.**

## Client reads (mnem-archivist `mnembook.client`) — forward-looking
- `channel_for_book(book_uuid) -> int|None` — `BookUuidToChannel` read.
- `book_uuid_of(channel_id) -> str|None` — the channel's `book_uuid` field.
- `books_for_address(address) -> list[(channel_id, role)]` — `ChannelMembership` prefix via `query_map`.

These degrade to `None`/`[]` on the pre-upgrade chain (the maps don't exist yet) and light up once the
runtime upgrade ships; unit-tested against the fake now.
