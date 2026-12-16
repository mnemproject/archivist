# mnem-archivist — architecture

The synthesized model: **the chain is the sole coordinator and a public skeleton of pointers; everything
with meaning is sealed content addressed by kuri; nodes are self-contained; content-addressing makes every
replica interchangeable and self-verifying.** This doc is the durable design; the cold-start walkthrough,
the holes, and the additive pallet draft live in [`lookup-discovery-design.md`](lookup-discovery-design.md);
the ordered build slices live in [`build-log.md`](build-log.md).

## 1. Principles
1. **The chain is the only shared component** — coordinator + notification bus. It holds a *public
   skeleton*: kuris (hashes, not data), the ACL (`actants`/`listeners`), `NodeInfoMap` (IPs), the bookUUID,
   membership, the commit-thread lock. Nothing semantic.
2. **Everything semantic is sealed content** — the descriptive `metadata`, the `functional_metadata`, the
   folder yObjs, the leaves are *all* sealed yObjs fetched **by kuri** from a host, behind auth, then
   decrypted with the per-book read key. One uniform fetch+decrypt path; no special-casing.
3. **Content-addressing ⇒ integrity + interchangeable replicas** — any host's copy of a kuri is identical
   and self-verifying (re-hash). Completeness is set membership (a root closure / a commit chain).
4. **Nodes are self-contained** — a full node carries gateway + local lite index + content store + local
   outbox + a chain client. The chain coordinates *between* nodes; nothing else is shared.

## 2. The node model
- **Full / permanent node** — an actant or listener that has published an IP (`NodeInfoMap`) and runs an
  always-on server. It **follows the chain**, maintains its indexes + content **incrementally**, and
  **exposes** an index API + a content gateway. Several per book = redundancy + the durable home.
- **Lite client** — a user's device. **Ephemeral**: its local index/cache can be **wiped anytime** because
  the chain + permanent nodes are the truth. It **borrows** a permanent node's index/gateway over the
  network, and **verifies** every answer (§6). A full node and a lite client differ only in whether they
  persist + serve.
- **Local vs remote actant is only network location.** The write protocol (§5) is identical wherever the
  actant runs; any actant with write-ACL + the lock can update a folder.

## 3. Public skeleton vs sealed content — the privacy ladder
| | on-chain (public) | sealed (fetched-by-kuri, gated) |
|---|---|---|
| what | kuris, ACL, `NodeInfoMap`, bookUUID, membership, commit lock | descriptive metadata, functional_metadata, folder yObjs, leaves |

- **Non-listener:** learns a book *exists* (bookUUID) and *where* it's hosted (NodeInfo) — nothing about
  what it is or contains.
- **Listener (holds the per-book read key):** decrypts metadata (catalog context), functional_metadata
  (rich host inventory), and content. **One read key per book decrypts all of it.**
- **Bootstrap is key-free:** `candidate_hosts` is pure chain reads, so a fresh keyed listener discovers
  hosts *first*, then fetches + decrypts the gated yObjs through them — no chicken-and-egg.

## 4. Indexes — node-local, lite, rebuildable caches
Two caches, both **per-node-local** (the index backend is independent of where content lives: **sqlite is
the default on ANY node — local box or cloud VM, a file beside the node**; Datastore is an **optional,
explicit opt-in** for a serverless / multi-instance cloud index, never implied by "cloud" — a node-local
choice, never a shared DB). The chain absorbed the coordination a remote index used to do, so there is
**no remote index tier**:
- **Lookup-path index** — `(book, path) → kuri`. The tree projection; rebuildable from root_kuri.
- **Catalog index** — the user's books + their decrypted metadata. Tiered:
  - *Tier 0 (chain, instant):* `books_for_address` → bookUUIDs, channel ids, role, the metadata/root kuris.
  - *Tier 1 (fetch+decrypt, gated):* the descriptive metadata → cache the **decrypted** name/summary
    locally (the user's authorized device), keyed by metadata-kuri, refreshed only when that kuri changes.
  - *Tier 2 (tools):* navigate/retrieve content on demand.

## 5. The write path — lock-first, structure vs bulk
Location-independent; any actant runs it. The commit-thread lock holds the root stable, so there is **no
rebase loop** — only the small *structure* goes under the lock, and the *bulk* is replicated outside it.
- **structure** = folder yObjs + commit yObj + descriptive metadata (small; the only part that depends on
  the root).
- **bulk** = the leaf bytes (immutable + root-independent → replicated *outside* the lock, or not at all).

1. *(no lock)* compute kuris; replicate the **bulk** leaves per the book's policy — push to "ready"
   receivers (attempt-until-N), or **skip** (deep archive: they already live on the origin disk).
2. **lock** → refresh to the current root (stable under the lock) → **arrange** (cascade → new root_kuri +
   commit yObj).
3. **push the structure delta** to receivers (small, fast).
4. **anchor** root_kuri (CAS = a backstop against lock-expiry) + file arikuris + bump the commit
   head/seq/size → **release**. The actant's local copy is then disposable.

**Replication is advisory, never a gate.** Anchoring does not hard-block on a copy count; a low (even
single) copy is safe to *commit*, and the follow/pin layer (§7) raises it later. The archivist skill
**reports** the copy count and **recommends** raising it — **1 = at risk · 2 = good · 3 = best** — but it
stays optional and operator-driven. The per-book/per-subtree policy is `{ structure: min≥1 (always
browseable), bulk: N | pin-to-origin }`.

## 6. The read path — discover, fetch-by-kuri, verify, cache, decrypt
1. **Resolve** path→kuri. A fresh node has no projection, so resolution **is a fetch-walk**: fetch folder
   yObjs **by kuri** (`mnem://<book>/objects/<kuri>`) from a host, parse, descend. The gateway must
   **serve-by-kuri**, not only by path.
2. **Discover** — `candidate_hosts(channel)` = actants ∪ listeners ∩ `NodeInfoMap`, tried in **reach-tier
   order**: self cache → LAN (mDNS) → public.
3. **Fetch + verify + cache** — pull the sealed bytes, **re-hash to verify**, write-through to the local
   read-through cache. A host that lacks the bytes is a miss → next host.
4. **Auth** — *intra-deployment:* a fast shared-HMAC capability (the index mints, its gateway verifies).
   *Cross-node:* the reader **signs the request with its substrate key**; the host verifies the signature
   **and checks the on-chain listener set** — the **chain is the shared trust anchor**, no shared secret.
   Sealed bytes are defense-in-depth (a bypass yields ciphertext).
5. **Decrypt** with the per-book read key.

**Trustless lite clients.** A lite client borrows a permanent node's index but never trusts it: kuris are
content-addressed (re-hash), the root is on-chain, and the index can serve the **Merkle path** (the folder
yObjs root→leaf) as a **proof** the client verifies against the on-chain root_kuri. A wrong/malicious index
cannot fool a verifying client.

## 7. Propagation, stability & deep archive
- **Push (eager):** the writer delivers the delta to the receivers it can reach at commit (§5).
- **Follow/pull (lazy, peer-to-peer):** any node raises its copy count from **any** healthy
  `candidate_host` via `sync_tree` (Merkle-pruned, `O(delta)`) — reactively (a follower **subscribes** to a
  channel's `custodian_metadata` change → replays the commit-delta into its lookup index, F1), continuously
  (the Replicator), or on-demand (pin book B). **This is why a low push target is safe:** the same
  primitive fills the target back up from whatever hosts exist.
- **Stability** = the *structure* (small) is always replicated → a book is always **browseable**; the
  *bulk*'s durability is the operator's advisory choice (§5).

### Deep archive (cold data on an intermittent disk)
Content-addressing **decouples identity from availability**, so "indexed but offline" is a first-class state:
- **KURI + index ≠ availability** — compute kuris, build the tree, anchor the root; the bytes can stay on a
  disk that's usually unplugged.
- **Structure replicated, bulk on the origin** — the tree + commit + metadata replicate to stable nodes
  (always browseable: names, sizes, metadata), while the **bulk leaves stay on the disk** (`bulk:
  pin-to-origin`, the sole sovereign copy).
- **The disk is an intermittent host** — connected, the actant runs a media server over its per-book store
  + publishes its IP (`node_updated`) → it joins `candidate_hosts`; disconnected, fetches just miss. The
  reach-tier fetch already handles a sometimes-down host — **no new mechanism**.
- **Read result `SourceOffline`** — when content is *indexed* (resolves) but no host serves it, the read
  returns an explicit **indexed-but-offline** result (carrying the kuri + the known offline hosts), not a
  404 — so the reader/intelligence says *"exists on drive X, currently offline — connect it."*
- **Physical tie-in** — the bulk's location is a `storage_location` yObj (+ QR) in the inventory, so even
  offline you know which disk holds it.
Deep archive is not a special path — it's the `bulk: pin-to-origin` policy + an intermittent host + the
`SourceOffline` state.

## 8. The intelligence layer
The read-side agent. Context = the **catalog + the selected book's metadata** (small); deep content via
**tools** (`list`/`navigate`/`retrieve`/`search`) on demand — never feed a million kuris to the model.
Bidirectional and self-reinforcing: on **write**, the Intelligence Server analyzes a document → picks the
yType → generates rich **metadata**; on **read**, that same metadata is the agent's routing context. The
three layers: **master skill** (infra) · **archivist sub-skill** (content tools) · **intelligence**
(conversational context + tool use).

## 9. Identity & keys
- **Principal (YIP-0004):** a self-signed multi-key identity; `address → principal yObj` (registry +
  discoverable home) gives a user's other keys → "my books" = the union over the principal's addresses.
- **Content-key distribution:** per-listener wrapped content keys (`listener → sealed(content_key)`) with a
  discoverable home (channel metadata / a key-grant yObj); a new listener fetches + unwraps their copy.
- **Cross-node auth** (read push + fetch) = a signed request + an on-chain ACL check (§5.3, §6.4).

## 10. The chain's role (and the additive draft)
The chain coordinates and notifies; it stores no content. The two additive changes that close the lookup
holes — `book_uuid` on the channel + `BookUuidToChannel`, and the `ChannelMembership` double map — are
specified in [`lookup-discovery-design.md`](lookup-discovery-design.md) §"Chain draft". Applied **attended**
via the forkless runtime-upgrade path; the matching client reads (`channel_for_book`, `book_uuid_of`,
`books_for_address`) are built and degrade gracefully pre-upgrade.
