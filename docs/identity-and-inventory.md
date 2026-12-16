# Identity & Inventory

How an operator's identity and infrastructure are modelled, named, resolved, and kept drift-free.
This is the conceptual spine the services and the chain implement; the build-out is in
[`inventory-preservation-build-plan.md`](inventory-preservation-build-plan.md).

> **One-line model:** the chain is the control plane (auth + content roots), `index + media` are the
> data plane (serving), bytes are content-addressed (blake3 kuri). Identity and infrastructure live as
> sealed yObjs in **one inventory book** — itself just a channel — resolved through the same
> `index + media` that serve every other book. **No new service.**

---

## 1. Scope boundary — the one test

> **Does this object help *run or hold* the archive, or is it something the archive is *about*?**

- **Runs / holds it → infrastructure.** Belongs in the **inventory book** (this document): the operator's
  custody graph — what runs, what holds keys, where the bytes are.
- **The archive is *about* it → a subject.** Belongs in a **content / collection book**: a mnembook,
  optionally with a physical-object record + a location. Artworks, posters, paper certificates, the
  property itself.

Both registries share one toolkit — an object yObj, a QR → serving permalink, a location, a mnembook —
but they are **different books**. Keep the inventory pure: it is infrastructure custody, never a
catalogue-of-everything. (A TLS cert is infra → `credentials/`. A *painting* is a subject → a collection
book. A VR headset as a gadget is neither and is out of scope; as a museum piece it is a subject.)

---

## 2. The inventory book

The inventory book is **one channel**. By the sequential-id rule it is usually channel 1 for the founding
operator, but channel-1 is **not** special-cased anywhere — see §6. The `index` (`:8067`) and `media`
(`:8066`) that serve that channel *are* the "inventory service"; there is no dedicated inventory daemon.
Reads are gated by the channel's listener set; writes ride the in-process content write-path
(`PrincipalBook.put_asset` → `Archiver.upload` → seal → content-address → `add_arikuri`).

### The seven folders

> **The folder convention is the book's TAXONOMY, externalized as data.** These seven folders + the
> ytype→folder routing + the shard strategy are the **`inventoryBook` taxonomy** — versioned data in the
> [`mnemproject/taxonomy`](https://github.com/mnemproject/taxonomy) repo, bundled in-repo at
> `services/content/content/taxonomies/inventoryBook.taxonomy.json` and loaded by
> `content.taxonomy.load_taxonomy("inventoryBook")` (not hardcoded in `inventory.py` any more). The
> inventory book is "a TreeBook with the inventoryBook taxonomy"; other book types (`propertyBook`, …) have
> their own taxonomies. Update the convention via the taxonomy repo → `ops/mirror-taxonomy.py`, exactly like
> the yObj-schema re-mirror; a bundle drift test fails if the snapshot goes stale.

Every entry is a sealed, content-addressed yObj under a sharded lookup path
(`<folder>/<aa>/<bb>/<id>.yobj`). **Shard UUID paths by the UUID; shard the address path by
`blake3(address)[:2]/[2:4]`** — never by the ss58 string (every address on a chain shares the network
prefix, so raw-prefix sharding is degenerate).

| folder | holds | located by |
|---|---|---|
| `principals/` | co-signed multi-key identities (person \| org); each address signs the `principal_id` | — |
| `addresses/` | **ss58 on-chain keypairs only**; key-class + lifecycle | `sealed_on` a device |
| `devices/` | one folder, `device_kind` discriminator (machine \| hardware_wallet \| …) | `within` a location |
| `services/` | running software (validator \| index \| media \| coordinator); sole owner of node-role | `runs_on` a device |
| `locations/` | physical **or** logical places (rack \| room \| site \| region \| safe); nestable | `within` a parent |
| `storage/` | where content **bytes** live (cloud_object_store \| harddisk \| vault \| tape) | `within` a location |
| `credentials/` | off-box **non-ss58** secret custody (seeds, node keys, GRANDPA, session keystores, SA keys, deploy keys, DNS tokens, TLS keys) | held by a device / off-box |

**Function determines the folder.** What an object *does* (its custody predicate) decides where it is
catalogued — never its material. A drive that content is `stored_on` → `storage/`; a drive a key is
`sealed_on` → `devices/`. One object, one folder, one kuri.

### Storage vs location — they are different layers of "where"
A **location** holds physical *objects* (it is a place). **Storage** holds content *bytes* (it is a data
vessel). They chain — storage sits *at* a location, it is not one:

```
content --stored_on--> storage --within--> location      (a bucket / disk, which sits in a region / rack)
key     --sealed_on--> device  --within--> location
service --runs_on-->   device  --within--> location
```

`location` is the terminus (everything bottoms out at a place, physical or a cloud region). `storage` and
`device` are the middle layer (vessels). Separating them is what lets a disk *move* (change one `within`
pointer) without losing its identity or its `stores` record.

### What is **not** a folder
- **network_policy, network_observation, endpoints** — facets of the device/service they front, not
  folders (promote only when one policy provably fronts many hosts).
- **book / channel** — a book *is* a channel; its ACL, custodian, `root_kuri`, and membership stay
  **on-chain**, read live, never duplicated. The only inventory-side fact is "which of my services serve
  which channel," carried as a `serves` edge on the `services/` yObj.
- **cloud_account, certificate** — attributes for now (provider ref on storage/devices; `expires` on the
  service the cert fronts). Graduate to folders only when shared-at-scale or independently rotated.

---

## 3. Edges — the closed predicate vocabulary

Edges are **embedded directional pointers** in one authoritative direction, reverse derived. This is
required by content-addressing: a fresh node verifies a self-contained yObj without a global index.

```
custody:            sealed_on   runs_on   stored_on   within
identity/relational: controls   signs_with   serves   supersedes   replicates
```

- **`controls`** (principal → address) is the co-signed claim; it carries key-class (control \| operational)
  inline. **`supersedes`** (address → address) forms the key-rotation chain. **`replicates`**
  (storage → storage) records a second copy (the ≥2-replica durability assertion).
- **One authoritative direction, reverse derived.** Store `device → location` once; derive
  `location → its devices` by index. Never author both ends — that is where drift returns.
- **No derived / cached fields in immutable yObjs.** A "cached" role on a device goes stale the instant
  a node moves hosts and can't be refreshed without re-sealing. Authoritative facts live in exactly one
  home and are read live (node-role from `services/`, ACL from the chain).

**Highest-leverage rule: the predicate set is a CLOSED, validator-enforced enum.** Today edges are
free-text strings, so a typo'd `within` passes validation and corrupts an *immutable* content-addressed
yObj. Pin the vocabulary in the schema (a `custody:` / `identity:` namespace) so the validator rejects an
unknown predicate. See the yettagam schema audit.

---

## 4. Identity

- **Principal** (`principals/`) — a stable identity. The yObj is a **co-signed multi-key claim**:
  `keys = [{address, signature, class}]` where each address signs the `principal_id`. Self-verifying and
  forgery-proof — *no one can fold your address into their principal without your key*. One folder, with
  `person` / `org` subtypes and a polymorphic controller (an org's controller is a principal, not a key).
  Carries the principal's **X25519 encryption pubkey** (the read-grant seal target) as a key *purpose* —
  **never** in `addresses/` (that would corrupt the "addresses are ss58" invariant).
- **Address** (`addresses/`) — an **ss58** on-chain keypair only. Carries **key-class** (control = may
  authorize principal-level grants; operational = acts but cannot expand the principal) and **lifecycle**
  (`status` active \| revoked \| superseded, `supersedes →`, `valid_from` / `expires`). Does **not** store
  scribe/actant/listener/custodian membership — that is chain-owned, read live.
- **Credentials** (`credentials/`) — the secret material that is *not* an ss58 chain identity: seeds,
  node keys, GRANDPA keys, session keystores, SA keys, deploy keys, DNS tokens, TLS keys. The split is
  clean: `addresses/` = public on-chain identity; `credentials/` = secret material + custody (incl. *where
  this address's seed lives*). This is the operator's mandatory key-custody table — the thing most
  dangerous to lose — and `addresses/` structurally cannot home it.

---

## 5. Resolution

```
find_inventory(addr):  PrincipalChannelOf[addr]      # one on-chain map read; None ⇒ not bootstrapped
find_principal(addr):  → that channel → walk principals/<aa>/<bb>/<id>.yobj  (verify co-signatures)
"my books"          :  union of books_for_address over the principal's *verified* addresses
```

The address's `sealed_on` device, and that device's `within` location, give the signing path (hardware
wallet → device prompt; server → that infra; local → local key) and the physical whereabouts.

---

## 6. The on-chain resolver — one additive map, no tag, no directory, no convention

Discovery is a single keyed map, mirroring the existing `NodeInfoMap`:

```rust
#[pallet::storage]                                   // operator key -> its inventory channel, 1 per address
pub type PrincipalChannelOf<T: Config> = StorageMap<_, Blake2_128Concat, T::AccountId, u64>;

set_principal_channel(channel_id):                   // self-keyed -> no hijack
    require Channels::contains_key(channel_id)
    PrincipalChannelOf[signer] = channel_id          // overwrite = migration, O(1)
```

- **Scales** because resolution is a **keyed O(1) read**, independent of channel count — the same
  discipline the pallet already uses (`ChannelsPerListenerMap`, `ChannelMembership`). Never enumerate
  channels; "list all inventory channels" is an off-chain indexer job over the map's (tiny, O(operators))
  value set.
- **No purpose tag** — the map *is* the designation; a tag would be a redundant second copy needing a scan.
- **No directory** — the map is the directory when federation arrives; the co-signed principal claim is
  self-verifying so it can travel out-of-band. Discovery and public-identity both dissolve into "the chain"
  and "the signature."
- **No convention** — channel-1 is just the id the first inventory channel got, recorded in the map like
  everyone else's. Resolution never hardcodes `1`.
- **No migration** — adding a map is strictly additive. **Bake it into the metarium template from
  genesis** so every chain has inventory resolution and federation never needs a runtime upgrade.
- **Empty entry = bootstrap signal.** `PrincipalChannelOf[me] == None` ⇒ inventory not yet established ⇒
  run onboarding (create the channel, write the first principal yObj, set the map).

---

## 7. Federation (later, but the model already supports it)

Inventory is **always per-operator**; the single-operator deployment is just N=1. An *operator* is a
principal that runs infrastructure and owns an inventory channel — not a new type.

- Cross-operator resolution degrades **correctly**: **WHAT** an address may do is always on-chain
  (authoritative); **WHO** it is is resolvable via its co-signed claim *if published to you*; **WHERE** its
  devices/locations are is private unless the owning operator grants you listener access. Sharing
  inventory = granting listener access (existing ACL machinery).
- **Sensitivity tiering is the only reason to have more than one inventory channel** — a channel has a
  single read-ACL, so publishing your identity (`principals/addresses/services`) while hiding your
  `locations/` requires two channels. This is a per-operator privacy choice, *not* a federation mechanism.
- Governance precondition: per-operator inventory presumes operators can mint their own channels
  (custodian rights) — the consortium / multisig-sudo direction the scribe-gate + coordinator work already
  builds toward.
