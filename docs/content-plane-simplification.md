# The content plane, simplified — chain-as-CAS, two shared buckets, a reduced index

> **Status: BUILT (2026-07-09, same day) — all six §10 items landed on `feat/content-plane-simplification`.**
> What each shipped as: **1** channel-ACL table (`index/acl_projection.py`, watcher `--index-db`,
> `INDEX_ACL_FROM_TABLE=1` opt-in on the index, `GET /acl/status`, `ops/index-acl.py status|resync`) —
> the `--store-ref` flag also wires #184's path→kuri refresh, which was never wired in the production
> daemon; **2** action-log commit (`content/action_log.py`, `Stack.action_session`/`anchor_actions`,
> signed summaries — commit ytype 2.1.0/YIP-0018, `ifGenerationMatch=0`+crc32c PUTs with the
> `PreoccupiedName` alarm, the metadata-only `verify_present_meta` gate); **3** two-bucket store
> (`ops/provision-content-plane.sh` + `grant`, `install_app(content_store_ref=…)` → the `<app>/<book>/…`
> prefix + workload-identity deploys, `ops/orphan-gc.py` reachability GC, `ops/prefix-usage.py`);
> **4** loops cut-over PREPARED, not deployed (`ops/loops-tier1-cutover.md` — the worker lives on ch15;
> the two known deploy blockers gate the push); **5** public plane primitives (`content/public_mirror.py`
> anchored-visibility gate, `ops/depublish.py` runbook; `allUsers` = get-only); **6** infra watch
> (`ops/rpc-pool-watch.py` — evidence-based RPC-pool proposals + ACL-gauge fold-in). Deferred by design:
> §8's multi-user write pattern; the `objects/`/`files/` physical split (the tree layer already carries
> the logical split; migration stays a mechanical copy when wanted).
>
> Original status: DESIGN (2026-07-09), agreed direction. Product of the loops go-live
> scaling investigation (iyal + the loops-operator session), then hardened by a three-lens review
> (security adversary / codebase-consistency / decision-fidelity; findings folded in below and
> itemized in the closing amendments note). Companion to
> [storage-master-architecture.md](storage-master-architecture.md) (#184): that doc's gates, watcher,
> and incremental refresh are the substrate; THIS doc pins **who must transit the index (almost
> nobody), what the store looks like (two shared append-only buckets), and what a write is (an
> action-log commit)**. §10 is the build plan for the implementation session.

> Terminology: **CAS in this doc always means compare-and-swap** (the chain's atomic root
> advance). The content-addressed store is GCS and is always called that — never "CAS". **R3** is
> the request-auth scheme the index already speaks (a chain-key delegation vouching for an
> ephemeral device key + a device-signed request token; see `content/reqauth.py`).

## 1 · Why — the wall we hit

loops go-live kept 500ing against a *correct* application: every content read and write in the
deployed worker's anchor path transited the index (`/authorize-request` per object), and each
authorize did an **uncached, per-request chain ACL query** over a **cold RPC connection** — 0.3s
warm, 17–20s cold, timing out whole anchors. A tree-walk of N objects paid the cycle N times. The
diagnosis generalizes:

> **The architecture was over-protective: the full permission cycle sat on hot paths that never
> needed it.** The permission layer is right for the general case — it stays. But parties that
> already hold credentials and keys were being routed through a broker that exists for parties
> that don't.

The fix is not to weaken the permission layer; it is to **relocate it to the one boundary that
needs it** and let everything else run on the primitives that were already trustless.

## 2 · First principles — what each plane IS

**The chain is the state machine and the compare-and-swap.**
- One `root_kuri` per channel, advanced by an atomic CAS
  (`update_custodian_metadata(from → to)`), actant-gated by the chain itself.
- **Actants read and write the chain directly, over any RPC node — there is no "master RPC".**
  Chain nodes scale horizontally. **RPC capacity is a custodian-operated elastic pool: the
  custodian's infra watch monitors chain-RPC usage and scales RPC servers up AND down as
  required.** This is load-bearing, not a footnote: tier-1 (§4) moves every first-class app's
  reads and writes onto chain-RPC + GCS, so RPC load grows with app count — GCS scales itself;
  the RPC pool is the one piece the custodian must actively scale.

**GCS is the content-addressed store.** Truth for bytes. Objects are keyed by their blake3 hash
(the kuri), so the store is write-once by *content*: a name can only ever hold the bytes that hash
to it (readers verify on read — a substituted blob is rejected, never served; the verifier
enforces an **allowlist of strong hash schemas** and never trusts the schema named by the
artifact — the x:enum lesson: closed-vocabulary walls are re-checked at decision time).

**The index is a derived broker. It holds no truth.** Chain is truth for roots; the bucket is
truth for bytes; the index is rebuildable from both. Its one irreducible job (§5): broker
ACL-gated, TTL-limited access to the *private* store for principals who do not hold bucket
credentials. Everything else it does is a bypassable accelerator.

**Isolation is cryptographic, not infrastructural.** This is the load-bearing inversion — the
reason the store can stay coarse (§3) and the index can come off the hot paths (§4):

| property | enforced by |
|---|---|
| confidentiality | the **per-book seal** — other tenants read only ciphertext they cannot decrypt (note: the seal hides *content*, not object size/count/timing — see §9 residual risk e) |
| integrity | **content-addressing** + verify-on-read — wrong bytes are unservable |
| membership ("in the book") | the **chain anchor** — only content reachable from the anchored root is in a book; loose blobs are ignored |
| anti-destroy | **create-only IAM** (no delete ⇒ no overwrite, see §3) + custodian-only GC |
| write authority | the **chain CAS** — only a channel actant can advance the root |

IAM/bucket boundaries therefore do no confidentiality work. They are *operational* boundaries
(credential scoping, hygiene), and can be coarse and few.

## 3 · The store — two shared buckets, append-only, forever

**Per deployment, exactly two buckets, regardless of app count.** 1000 applications is still two
buckets — never 1000 (bucket-per-tenant is IAM sprawl, lifecycle sprawl, and global-name
management for zero *confidentiality* gain, because isolation is cryptographic).

- **`gs://<deployment>-content` (private).** Sealed, content-addressed. Every app's private
  content, namespaced by prefix. Already exists (e.g. `gs://<bucket>`).
- **`gs://<deployment>-public` (public).** Cleartext, content-addressed, world-readable, fronted
  by a CDN. A **derived serving mirror** (§7) — disposable and rebuildable from the sealed truth,
  never canonical.

The only justified exceptions to "shared" are per-customer regulatory needs (data residency,
CMEK) — exceptions, not the pattern.

What the shared bucket *does* pool — acknowledged trade (review F10): **availability and cost**,
not confidentiality. A buggy tenant can write unbounded objects it can never delete (the
custodian eats the storage bill), and per-bucket request limits are shared (a noisy neighbor can
draw 429s that touch other tenants). Compensating controls, custodian-side: per-prefix
storage/request monitoring, cost alerting, and quota-by-policy — see §10 item 3.

### Append-only by IAM construction

Tenant runtimes get a **custom role of `storage.objects.create` + `storage.objects.get`** on the
private bucket — **no `storage.objects.delete`, no `storage.objects.list`**.

- **No delete ⇒ no overwrite.** In GCS, *replacing* an existing object requires
  `storage.objects.delete` (an overwrite is delete+create; `roles/storage.objectCreator`
  explicitly cannot replace). So create-without-delete makes every object name **write-once**:
  a tenant cannot destroy or clobber anything — including its own history. Object versioning is
  optional belt-and-braces, not required for this property. (Review-verified.)
- **Creates are preconditioned:** every tenant PUT uses `ifGenerationMatch=0` ("name must not
  already exist"), so colliding with an occupied name is a **detected conflict**, never a silent
  no-op — and a conflict whose stored crc32c differs from the bytes being pushed is an **alarm**
  (someone pre-occupied a content name with wrong bytes; see the residual-risk note below).
- **No list needed.** Content-addressed readers never enumerate: they **tree-walk their chain
  root** (root folder yObj → child kuris → …) and fetch every object by **exact name**. Exact
  `get` composes cleanly with prefix conditions; `list` — which IAM conditions cannot
  prefix-filter (the `prefix=` query param is client courtesy, not enforcement) — is simply not
  used. (Side effect worth knowing: create+get implicitly permits GCS `compose`; composite
  objects carry no md5, one more reason everything below standardizes on **crc32c**.)
- **The custodian is the sole reaper — and orphan GC computes reachability; it is NOT a GCS
  lifecycle age rule** (review F4). Lifecycle predicates cannot express "reachable from the live
  chain root": an anchored folder object untouched for a year is age-identical to rebase litter,
  and during a commit the freshly-pushed closure is *by definition* unanchored until the CAS —
  an age rule would eventually reap live content and can race in-flight commits. So: the orphan
  reaper is a **custodian program** that tree-walks the live roots (+ the recent commit-summary
  chain) and deletes only what is unreachable **and** older than a grace window exceeding the
  maximum anchor latency (including optimistic-ACK retry horizons, §8). Plain GCS lifecycle
  rules are reserved for prefixes that are *born ephemeral* (e.g. a designated live-segment
  scratch space), never for the shared content namespace.

### Prefix grants — the durable capability that removes the index

A first-class app runtime authenticates as a **long-lived, prefix-scoped service account** —
that is the requirement; for Cloud Run runtimes the natural instance is the service's workload
identity (no key file to distribute or rotate) — with the create+get role **condition-scoped to
its own prefix**:

```
resource.name.startsWith("projects/_/buckets/<deployment>-content/objects/<app>/")
```

This is a **long-TTL capability to a sub-tree of the store**, held by the app — versus the
index's per-request short-TTL signed URLs. Same concept, different holder:

| | credential-less party | first-class app |
|---|---|---|
| capability | short-TTL, **minted per request by the index** | long-lived, **held by the app** (scoped SA) |
| index in the loop | yes | **no** |

The prefix condition is **write-hygiene, not a security wall** (the seal is the wall) — but the
review sharpened what a misconfigured `startsWith` costs (F6): because names are content hashes
and write-once, a tenant with an over-broad create scope could **pre-occupy a predictable
content name in another prefix with garbage**, making the victim's future object permanently
un-writable at that name (targeted denial of that object, not mere litter). Three cheap layers
close it: strict trailing-slash hygiene in conditions (`<app>/`, never `<app>`), the
`ifGenerationMatch=0` + crc32c-mismatch alarm above (pre-occupation is *detected*), and the
custodian as the only principal able to delete/repair. Confidentiality is never at stake either
way — that remains the seal's.

### Layout

App id above book, then the two content kinds, both hash-sharded identically. (Note: this
files/objects split is **physical-layout NEW** — today the split exists logically in the tree
layer only, over a `<book_uuid>/<schema>/<aa>/<bb>/<hash>` physical scheme.)

```
<app>/<book_uuid>/objects/<hash_schema>/<aa>/<bb>/<hash>.yobj    # sealed yObjs (records, folders, commits)
<app>/<book_uuid>/files/<hash_schema>/<aa>/<bb>/<hash>.ydata     # sealed native bytes (media, segments)
```

- `<app>/` on top gives every app **one stable prefix condition forever** — adding a book never
  touches IAM.
- Logical paths (`/directory/…`, `/stream/sessions/…`) live **inside folder yObjs in the tree**,
  not in GCS key names — GCS keys are pure content addresses; the tree is the namespace.
- Migration stance (recommendation, not a settled decision): existing books stay on the current
  layout; content-addressing makes migration a mechanical copy when wanted; new apps adopt the
  new layout.
- The public bucket mirrors the same shape, cleartext, plus rendered serving artifacts
  (e.g. `live.m3u8`).

## 4 · Access tiers — who touches what

```
TIER 1 · creds-holders            chain (any RPC) + direct bucket I/O + own content key
  app runtimes, custodian         → tree-walk the anchored root, exact GETs, decrypt locally
                                  → write direct (create-only, prefix-scoped), anchor via CAS
                                  → THE INDEX IS NEVER IN THEIR LOOP

TIER 2 · credential-less PRIVATE  the index (the broker) — the permission cycle, in full
  browsers, laptops, guests       → R3-verify → ACL table (O(1), §5) → resolve → TTL signed URL
                                  → bytes flow GCS ↔ client DIRECT (the index never streams)
                                  → "everyone else is throttled" — by design, and small

TIER 3 · PUBLIC                   the CDN over the public bucket
  stream viewers, site readers    → no index, no ACL, no crypto per viewer
```

Tier 1 is the loops fix: the runtime's signup/go-live/append anchors read and write its own
prefix directly and CAS the chain — the entire authorize-per-object cycle disappears from the
hot path. Tier 2 keeps the full permission layer for exactly the population it was designed for.
Tier 3 takes the high-fanout read path off our infrastructure entirely.

An app only ever *needs* the index for tier-2 access to its private content; an app with no
credential-less private readers (loops, in steady state) never exercises it at all.

## 5 · The index, reduced — a TTL-key broker with watcher-fed projections

What remains of the index is small, byte-free, and O(1) per request:

1. **The broker.** `POST /authorize-request` (read) and `POST /authorize-write` (mediated write)
   for tier-2 parties: verify the R3 delegation + device signature → consult the **local** ACL
   table → resolve path → kuri from the **local** projection → mint a short-TTL capability +
   signed GCS URL. The index holds the bucket credentials; that custody is *why* it exists.
   Bytes never transit it.
2. **Two projections, both maintained by the chain watcher** (#184's watcher, given a second
   duty). The chain is a state machine, so neither uses polling timers:

   Both projections ride the **block-digest listener** (2026-07-09, the scale rework —
   `bootstrap.block_events` + `ops/watch-channels.py`): ONE finalized-head subscription; each
   finalized block's EVENTS are read once and dispatched to registered handlers, so following the
   whole deployment costs O(events per block), never O(channels) — the shape that survives
   thousands of channels. The events are only ever the TRIGGER; the projected DATA still comes
   from storage (see the state-watching invariant below). New duties hook in as handler
   registrations, never new subscriptions or daemons. The digest is chain-wide, but each RECEIVER
   is **scoped to the custodian's channels** (`--custodian`, resolved from
   `Channels[cid].custodian` on-chain — never a hand-maintained list): the index only cares about
   its custodian's channels, and it is only *today's* receiver — a future notifier/mirror/agent
   registers its own handler on the same digest.

   **Who polls what (load placement):** the chain RPC node is the LIVE-WATCH surface; the index is
   the FOLDER-STATE resolver. An operator waiting on a channel (new messages, a request status)
   watches the chain directly (`subscribe_channel_roots`, or their own watch-channels daemon with
   a watchlist hook) and only then asks the index to resolve what the new root implies. Polling
   the index for liveness is wrong twice — it burdens the broker, and it polls a derived view
   that can only lag the chain. Chain for WHEN, index for WHAT. The RPC pool is the one
   actively-scaled resource (§4), so liveness load lands where scaling already lives.

   - **path → kuri projection** — BUILT (#184 workstream B): `project_delta` Merkle-pruned dual
     walk (never reads an unchanged subtree), fired per `ChannelCustodianMetadataUpdated` event
     — chain-wide, no watchlist, so it backstops writers that don't push the projection
     themselves (tier-1 runtimes, one-off custodian tooling) — with a roots SWEEP (one
     `query_map` of every channel's root, diffed against the index's own) as the (re)connect
     catch-up. Self-healing because it always diffs from the index's actual root (its
     ground-truth anchor is the current root, so it needs no cursor).
   - **channel-ACL table** — BUILT: `channel_id → {actants, listeners}`, a snapshot projection
     with a **finalized-block cursor**. Hardened spec (review F1/F2/F12):
       - **Watch STATE, not call/event shapes — for the DATA.** Every apply reads the membership
         **storage** wholesale at the finalized hash, whatever produced the change — a direct
         call, `batch`/`proxy` wrapping, sudo, or a runtime upgrade's new call path all end in
         the same storage write. This closes the decode-drift hole (an event-filter that
         silently skips an unrecognized shape while advancing the cursor — the
         `deployed-artifact-drift` failure class). The TRIGGER is event-gated (the scale
         rework): a digested block carrying any membership-relevant event — where an UNKNOWN
         metarium event id, an UNREADABLE block, `System.CodeUpdated` (a migration can rewrite
         storage eventlessly) and any `Sudo.*` act all count as relevant, conservatively —
         triggers the same wholesale apply; a provably-quiet digested range advances the cursor
         with no fetch (`advance_quiet`, which REFUSES while halted or before this process's
         first successful apply). A wrong trigger can only cost a redundant idempotent apply or
         skip a provably-irrelevant block — never a wrong table.
       - **Fail-stop, never skip-and-advance:** anything the watcher cannot decode halts the
         cursor and alarms; the cursor never moves past a block it did not fully apply.
       - **Applied at finality**, so a reorg cannot resurrect a revoked grant. "It can only
         ever be behind, never wrong" holds *by construction of application* (state-subscribed,
         fail-stop, finalized); corruption from external faults (a bad disk, a bug) is what
         break-glass covers, below.
       - **Two lag gauges, both fail-closed** (F2): `finalized_head − cursor` (the watcher is
         behind) **and** `chain_head − finalized_head` (finality itself is stalling — during a
         GRANDPA stall a revoke can be included-but-unfinalized and invisible; a stall past a
         bound is treated exactly like watcher lag). Past either bound, `authorize` refuses —
         **fail-closed, full stop; no fallback chain read** (an earlier draft's per-request
         fallback is deleted: it reintroduced the §1 bottleneck under precisely the conditions
         where it would stampede).
       - **Persisted, transactional:** the table and its cursor live in the index's persistent
         repository and advance in one transaction per block (set-idempotent applies make crash
         replay safe). Cold start re-derives via `force_resync` — during any re-derivation the
         table is authoritative-empty and authorize fails closed.
       - **`force_resync(channel?)`** — a deterministic re-derivation from finalized head state
         (cold-start and break-glass), *not* a scheduled sweep.
       - **Deliberately NO periodic corrective timer.** Timers are for lossy streams without
         ground truth; a finalized state-subscription with a fail-stop cursor is contiguous and
         replayable. (Decision: 2026-07-09, reversing an earlier draft. The security review
         suggested an *alarm-only* periodic divergence check as optional custodian monitoring;
         it is intentionally NOT part of the design — noted here so the option isn't lost.)

   This removes the index's **per-request chain RPC** — the actual bottleneck of §1 — and with
   it the cold-connection latency class entirely. The watcher keeps one warm chain
   subscription; `authorize` touches only local state.

3. **What the index *stops* being**: a mandatory hop for creds-holders; a per-request chain
   client; a book→bucket router (there is exactly one private bucket — the routing table an
   earlier draft required for per-app buckets is deleted by the two-bucket model); a thing whose
   latency can 500 an app's write path.

Because the watcher now carries two correctness-critical projections, it is explicitly
load-bearing: it needs liveness monitoring, and its failure mode is *brokered reads degrade*
(fail-closed) — tier-1 and tier-3 traffic is untouched by a watcher outage.

## 6 · The write — an action-log commit (chain-as-CAS)

The canonical write flow. Steps 1–4 are pure and unlocked; the lock window (5–9) contains only
the check, the (rare) replay, the gate, and the CAS.

```
SESSION      record actions: add / update / delete (path, content|asset)   ← immutable action-log
             native bytes stream to GCS async/chunked AS they are recorded (checksummed PUTs)
             ALL nondeterministic fields (timestamps, uuids, nonces) are pinned INTO the action
             at record time — replay must be byte-identical (see merge-safety, below)

PREPARE      1  load the base sub-tree of concern at snapshot root_kuri (tree-walk, exact GETs)
(no lock)    2  REPLAY the action-log onto it → the new tree          ← deterministic, idempotent
             3  hash everything → kuris (folders re-hash bottom-up to a new root)
             4  push the closure to GCS (checksummed, ifGenerationMatch=0 PUTs; record each
                object's size + crc32c for the gate in 8)

COMMIT       5  acquire the commit lock (short-lived mutex; the CAS in 8 is the real guard)
(lock,       6  root_kuri still == snapshot?
tiny)        7  if moved → reload live root, REPLAY THE SAME LOG onto it, re-hash,
                push the (few) new objects — step 8's gate then covers the rebased closure
             8  build the signed COMMIT-SUMMARY, push it, GATE, then CAS:
                  · the summary is a content-addressed object in the bucket ALONGSIDE the tree
                    (see below — not inside it), pushed like any other object
                  · PRESENCE GATE over the FINAL closure INCLUDING the summary: HEAD each
                    object — exists + size (the agreed contract); recommended hardening
                    (review F7): also compare the stored crc32c against the value recorded at
                    push, which upgrades the gate from presence to cheap correctness and
                    catches a pre-occupied name — metadata-only, no byte reads
                  · update_custodian_metadata(from = the root the tree was rebased to,
                                              to = new_root, commit = summary kuri)
             9  release the lock
```

**The action-log replaces the opaque closure.** Today `anchor_with_rebase` re-runs a caller
`refile()` closure on conflict — correct, but opaque: nothing constrains what a retry does. The
action-log makes the rebase a **pure replay of recorded intent** (persistable's discipline, see
provenance below): deterministic, idempotent, auditable, and — within the merge-safety condition
below — **mergeable**, because a targeted "add leaf X" replayed onto a moved base composes with
a concurrent writer's changes where a whole-tree rewrite would clobber them.

**Merge-safety, stated precisely** (review F8): replay merges cleanly iff the concurrent writers'
actions touch **disjoint subtrees whose ancestor chains still exist** on the new base. Outside
that condition — a delete of an ancestor folder racing an add beneath it, a file-vs-folder type
conflict at one path, moves/renames — the replay must surface a **conflict error**, never
silently pick a winner. And determinism is a discipline, not a given: any timestamp, uuid, or
nonce minted *during* replay changes the bytes and hence the kuri (breaking "same bytes ⇒ same
address ⇒ re-push is a no-op") — which is why every nondeterministic field is pinned at action-
**record** time (the loops session-id lesson, generalized).

**The presence gate answers durability; scope the integrity claims honestly** (F7/F9):
checksummed PUTs mean **transit** corruption cannot land (GCS validates crc32c and rejects a
mismatch — but validates only against the client-supplied checksum, and never blake3, so it
cannot check the kuri↔bytes binding); **verify-on-read** is what enforces that binding, at every
read, trustlessly. Between them, the pre-CAS gate's job is exactly: does GCS durably hold every
object the root is about to attest (HEAD exists+size — plus the crc32c comparison as the
recommended cheap upgrade). It runs inside the lock, over the **final** (post-rebase) closure
**including the commit-summary** — the chain must never attest a `commit_kuri` the store doesn't
hold. This is #184's `verify_present` write-gate with its placement and cost pinned.

**The commit-summary makes history index-free — and it lives beside the tree, not inside it.**
An earlier draft filed the summary "into the tree"; that is self-referential (filing it changes
every folder hash up to the root, so the anchored root could never equal the `to_root_kuri` the
summary names). Corrected shape — which is also exactly the shape kilai's existing `vcs_commit`
already has (`tree_kuri` + `parents`; this design *extends* those fields rather than inventing
new objects):

```
{ ytype: commit, from_root_kuri, to_root_kuri,            ← the transition (NEW vs kilai)
  manifest: { added: {path→kuri}, updated: {…}, deleted: [paths] },   ← NEW vs kilai
  previous_commit_kuri,                                    ← kilai's parents, standardized
  actions_count, committed_at, signer, signature }
```

The summary is a content-addressed object in the bucket, pushed and presence-gated with the
closure, and **attested by the chain** via `update_custodian_metadata`'s existing `commit_kuri`
parameter (no runtime change needed). History is then: chain → `commit_kuri` → summary →
`previous_commit_kuri` → … — a **walkable Merkle DAG in the bucket**, each hop naming its
content root; any creds-holder (or tier-2 reader, object by object) traverses full history and
diffs with no database.

**Rebase waste is accepted — and small.** Content-addressing means the *leaves* pushed in step 4
keep their kuris across a rebase (same bytes ⇒ same address ⇒ re-push is an idempotent no-op);
only the folder objects along changed paths (and the root) churn. The superseded folder objects
are unanchored orphans — invisible to every reader (§2 membership) and reaped by the custodian's
**reachability-computing** GC (§3; never an age rule) after its grace window. Pushing outside
the lock and eating this litter is strictly better than serializing uploads inside the lock.

### Provenance — what we took from persistable, and what we refused

Studied: the persistable_ae_v1 LBFS→VFS→KBFS pipeline (action models → prepare/replay → sign →
store → folder build → content-addressed store → commit summary → root advance).

- **Adopted:** the first-class replayable **action-log**; the **prepare/commit split** (heavy
  work outside the critical section); the signed **commit-summary** with
  `previous_commit_kuri`; **async content upload during the session**.
- **Worth considering later (not an agreed adoption):** persistable's `post_processing` manifest
  (deferred per-yObj work, e.g. transcode) as an optional commit-summary field.
- **Kept from mnem (better than persistable):** **auto-rebase** on a moved root (persistable
  fail-fasts and makes the user re-prepare); the **synchronous chain CAS** as the one
  authoritative advance.
- **Rejected:** persistable's central service root as immediate truth with **eventual, batched
  chain sync** — a service-of-record + chain-as-audit model that contradicts chain-as-truth,
  and empirically where its complexity and bugs concentrated (sequential-sync ordering, lock
  timeouts). Scaling the synchronous path is done by scaling RPC nodes and sharding books (§8),
  not by de-synchronizing the chain.

## 7 · Reads — and where the crypto runs

Crypto belongs at the ends; nothing in a hot path does per-viewer work in a box we run.

| plane | who decrypts | cost shape |
|---|---|---|
| tier-1 read (runtime/custodian) | the reader, locally (holds the key) | GB/s symmetric; negligible |
| tier-2 private read, native client | **the client** (sealed bytes via signed URL, verify + decrypt on device) | spread across clients; zero server crypto |
| tier-2 private read, keyless browser | the serving layer, as a **fallback only** | bounded: the granted audience is small by definition |
| tier-3 public read | **nobody** — cleartext from the CDN | zero |
| write (any tier) | encrypt once at ingest, at ingest rate | negligible |

**The public plane is a derived mirror.** For `visibility: public` content the runtime — which
holds the plaintext at ingest by definition — writes the sealed canonical copy to the private
bucket (truth, durable record/VOD; #184's "content lives on the master store" invariant is
untouched — the mirror is a disposable derivation of it, never a second source of truth) **and**
the cleartext copy + rendered artifacts (`live.m3u8`) to the public bucket. One encrypt at
ingest rate; **zero decrypts ever** on the serving path; the CDN absorbs the fanout.

**The mirror writer is gated — the one place the seal can't save you** (review F3). Everywhere
else in this design, a bug degrades to ciphertext or litter; a `visibility` bug at the mirror
writes **plaintext to a world-readable bucket, irreversibly**. So the mirror write is gated on
an **independently verifiable public marking**: visibility lives in the sealed, signed,
**anchored** record, and the mirror writer re-reads it from the anchored tree — never from a
request parameter or in-memory flag — and fails closed when it isn't provably public. Bucket
hygiene on the public side (F14): `allUsers` gets `objects.get` **only**, never `list`; and
note that content-addressed public names are an existence oracle (anyone can hash a guessed
low-entropy document and HEAD its name) — for public content this is usually acceptable by
definition, but it is a property, so it is stated.

**The one-way door rule — stickier than caches** (F15). Publishing is irreversible in practice:
edge caches and scrapers, *plus* the public objects themselves are write-once and the runtime
holds no delete — a stream that was ever public leaves its cleartext bytes at stable public
URLs until an explicit **custodian delete + CDN purge** (de-publishing is a custodian runbook
operation, not a visibility toggle). Therefore: `granted → public` is publishing; `public →
granted` cannot un-publish what was served; **visibility is decided before the first public
byte is written** — a live stream cannot retroactively narrow. Only content explicitly marked
public is ever mirrored; the transition is an explicit, recorded act — never a default.

## 8 · Concurrency & latency — the model, and an OPEN design area

> **Status: SETTLED (2026-07-09).** The SESSION PATTERN at the end of this section resolves the
> high-concurrency area: **18-second session windows, for DATABOOKS** (codebook writes are
> single-author and non-contentious — they stay on the direct kilai/anchor push, no sessions).
> The dedicated build plan is [app-session-write-pattern.md](app-session-write-pattern.md);
> it is being built on another machine — not from this worklist.

What is settled:

- **Per-book serialization.** A book's root advances at most once per block; concurrent writers
  on one book auto-rebase (step 7) and land sequentially. Correct, never lost — but the Nth
  simultaneous writer waits ~N × block-time. A single book is a queue, not a fan-in.
- **The same-leaf rule.** Rebase-replay merges cleanly under the §6 merge-safety condition
  (disjoint subtrees, stable ancestors — the action-log is what makes this true). Two writers
  mutating the *same leaf* are last-writer-wins. Therefore: **model concurrent facts as
  append-only per-actor records** (a check-in is a new leaf, never a mutation of a shared
  counter); derive aggregates on the read side or with a single bounded-rate roster writer
  (the loops pattern: per-stream books written per-segment, one directory book written only at
  go-live/end).
- **Latency budget.** Off-chain work (replay, hash, push, HEAD-gate) is ~hundreds of ms; the
  root advance costs ~1–3 block-times (inclusion vs finality) — seconds, set by consensus
  config, not by our code. Scaling RPC/validators raises *throughput* (parallel mutations per
  block), not single-mutation latency.
- **Parallelism = sharding.** Locks are per-book: writes fanned out across books/channels
  advance in parallel, bounded by chain capacity (which the custodian scales).
- **Optimistic ACK** for low-stakes writes: acknowledge after step 4 (bytes durable in GCS) and
  let the anchor land ~a block behind; reserve wait-for-inclusion/finality for writes whose
  semantics demand it. **If adopted, four constraints are load-bearing** (review F5) — an ACK
  is a durability claim about the bucket, not yet membership in the book, and without these it
  becomes a durability lie: (a) anchor retries are bounded and an anchor *failure* is surfaced
  asynchronously to the ACKed client; (b) the action-log is persisted and re-driven until the
  anchor lands (a crash after ACK must not lose the write); (c) orphan-GC's grace window
  exceeds the full anchor-retry horizon, so ACKed-but-unanchored bytes are never reaped;
  (d) retries of *later* optimistic writes rebase over the live root, so an earlier write whose
  anchor is still pending is not silently dropped from the base (order within one writer =
  re-drive the log in order).

### The session pattern (group commit) — the mnem application write pattern for DATABOOKS

> **SETTLED 2026-07-09: W = 18 s, databooks only.** Codebooks are exempt — single-author,
> non-contentious; they keep the direct kilai/anchor push. GCP-dependence (Cloud Tasks /
> Cloud Scheduler) is accepted — the pattern targets web-accessible apps, which are GCP-hosted
> anyway. Full build plan: [app-session-write-pattern.md](app-session-write-pattern.md).

**The idea: amortize N users into one anchor.** Parallel user requests append **actions** into a
shared, time-windowed **session** — which is exactly the §6 action-log, made multi-author — and
the session commits as ONE batch through the same replay → push → gate → CAS pipeline. Per-book
cost drops from N × block-time (the queue) to window + ~1 block for everyone in the window.
This is classic group commit; it is also persistable's LBFS session generalized from one author
to many, and mnem's own spool→drain made interactive — native, not imported.

**Who writes the commits: the app runtime, and only it.** Users have no chain seat; the
runtime's custodian-minted actant identity signs both the commit-summary and the CAS. Two-layer
provenance: the chain signature means "these actions passed my gates" (authenticated,
validated, faithfully replayed); per-user attribution lives **in the records** (append-only
per-actor leaves carrying their author, validated at record time). Optional non-repudiation
tier: users hold scope-bound `api_participant` credentials and sign their own action records —
provable against the runtime, still no chain seat. Multi-instance Cloud Run is ONE writer
identity; deterministic replay + the CAS make racing committers converge on the identical root
(lazy committer election — the chain arbitrates).

**Sessions are coordination-free.** The session id is a deterministic function of the time
window — `session-<floor(now/W)>` — so "get-or-create the active session" needs no lookup and
no lock: every instance computes the same name, atomically by construction (any explicit marker
uses `ifGenerationMatch=0`). "Locking" a session is implicit: the window closes when time
passes; late arrivals land in the next window (actions carry record-time-pinned timestamps, so
batch membership never affects the data).

**The two flows:**

```
REQUEST path (per user call, ~100–200ms, no chain, no lock)
  1  AUTHENTICATE  app session token → account_id
  2  VALIDATE      schema + entitlement; build the record with ALL nondeterminism pinned NOW
                   — never ACK what replay could reject
  3  RECORD        PUT action → sessions/<W>/<id>.action  (create-only; zero cross-instance
                   contention — every action is its own object)
  4  TRIGGER       ensure the NAMED delayed task exists: "commit-<book>-<W>", fires at
                   W.close (+grace) → POST /commit-window?w=<W>   — named ⇒ idempotent create,
                   so every request may attempt it; exactly one trigger per window
  5  ACK           only after action durable AND trigger exists → an ACK GUARANTEES a
                   scheduled commit

COMMITTER (an HTTP endpoint, task-fired — NOT a resident loop)
  1  CLAIM (opt)   sessions/<W>/.committing, ifGenerationMatch=0 — cheap duplicate-work guard
  2  COLLECT       read the window's actions
  3  PREPARE       (no lock) snapshot live root → REPLAY actions in order → hash → push closure
  4  COMMIT        (§6 lock window) re-check root / rebase-replay the same log / presence-gate
                   the final closure incl. the summary / CAS — runtime-signed
  5  MARK          sessions/<W>/.committed {root}      ← the recovery sentinel (one HEAD answers
                                                          "did W land?")
  6  MIRROR        (public content) write the cleartext mirror, gated on the anchored
                   visibility marking (§7)
```

**Event-driven, scale-to-zero — the loop is dissolved.** A resident committer loop is wrong for
bursty apps (alive for an event, dead for weeks): it means paying min-instances to poll empty
sessions. Here nothing app-specific runs when nothing happens: no actions → no sessions → no
tasks → zero instances. Under load, windows close back-to-back and the tasks fire back-to-back
— the "loop" emerges from activity and stops with it. The task queue's retry-with-backoff IS
the re-drive mechanism. **Cadence: W = 18 s, fixed** (≈3 block times — comfortably covers
inclusion, and anchored truth is never more than one window + ~a block stale; the book can only
advance once per block, so a small block-time multiple is the natural batch clock). An adaptive
refinement — commit a singleton immediately on an idle book — is a possible later optimization,
explicitly NOT v1. A daily janitor ping (Cloud Scheduler → sweep) is belt-and-braces; given
ACK-implies-scheduled it should never find work.

**Recovery — every arrow re-drivable** (deterministic replay makes the commit idempotent):

| crash point | state | recovery |
|---|---|---|
| after RECORD, before commit | actions durable, no `.committed` | task retry (or the janitor) re-runs the committer |
| mid-PREPARE / mid-push | partial closure (orphans) | re-drive: same log ⇒ same kuris ⇒ re-push is a no-op; orphans GC'd |
| after CAS, before MARK | root advanced | re-drive replays onto the new root ⇒ nothing to do ⇒ mark |
| duplicate committers | same log + same base | **identical root**; CAS lets one win, the loser's rebase finds no delta |

**Reads: session overlay.** Anchored truth lags by up to a window, so the app serves the
anchored tree **plus** the open window's pending actions, overlaid — read-your-write freshness;
the batching is invisible to users.

**Enumeration note.** The committer must enumerate a window's actions and tenants hold no
`list`. Pragmatic: grant `list` on the born-ephemeral `sessions/` scratch prefix only (it is
lifecycle-managed and litter-only — a defensible carve-out from the no-list rule). Purist
fallback: dense sequence names (`<W>/<n>.action` claimed via `ifGenerationMatch=0`) probed by
exact GET, at the cost of slot contention under high parallelism.

**Load-bearing constraints inherited from above:** the optimistic-ACK constraints (a)–(d) —
batching widens the failure blast radius from one user to one window, which is the price of
amortization and is acceptable *because of* the durable per-action record + idempotent
re-drive; validate-before-ACK; the GC grace window ≥ the full task-retry horizon (the same one
number as the anchor-retry horizon).

**Generalization — every public write lane is this pattern.** The request book's
ingress→spool→drain was already this machine, on a cron. Restated: *authenticate → validate →
record durably → ACK+schedule → batched anchored LANDING → watcher-woken FULFILLMENT.* The
split matters — landing (getting the interaction durably anchored in the book) becomes
event-driven and fast (seconds, batched under bursts), while fulfillment (auto-approve or
human-gated processing) keeps its own policy and cadence, now **woken by the §5 watcher**
(a request-book root advance IS the "new requests" signal) instead of polling. Applied to the
lanes we have:

- **the request book** (governance): kills two lived failure classes — the sat-in-spool-forever
  class (ACK now implies a scheduled drain; "the loop wasn't running" cannot strand a request)
  and the drain-cycle latency tax (requests land on-chain in seconds, not next-cron). The spool
  upgrades from node-local disk to the durable GCS scratch model.
- **mail** (send-mail → inbox) and **the join intake** (Packet-1 deposits): same landing
  machinery; seating/fulfillment stays custodian-gated as today.
- **app public writes** (check-ins — the originating case).

End state: **no polling anywhere in the pipeline.** The custodian's only resident processes
remain the shared, amortized ones (the two-duty watcher, the RPC-pool monitor, the GC sweeper);
per-lane cron loops dissolve into named tasks + watcher hooks.

## 9 · Security argument — what changed, what didn't

**The permission layer is not removed.** It is relocated:

- **Write authority** was never the index's — it is the chain's (actant-gated CAS). Handing a
  runtime direct bucket creds grants it nothing it couldn't already do as an actant; unanchored
  bytes are not in any book. The index's `/authorize-write` was a *credential handoff* for
  parties without creds, and remains exactly that for tier 2.
- **Read confidentiality** was never IAM's — it is the seal's. The index's ACL gate remains, for
  the only population that transits it (tier 2), now backed by a state-subscribed, fail-stop,
  finalized projection (a reorg cannot resurrect a revoked grant) that **fails closed** on
  either lag gauge (§5).
- **Destruction** is prevented by create-only IAM (no delete ⇒ no replace ⇒ write-once names)
  with the custodian as sole reaper, and the reaper computes reachability (never age alone).
- **Tampering** is prevented at read: content-address verification (strong-schema allowlist)
  rejects wrong bytes. Checksummed PUTs additionally stop transit corruption at write.
- **The residual risks, named:**
  (a) a prefix-condition typo ⇒ **targeted pre-occupation of predictable content names**
  (denial of those objects), detected by `ifGenerationMatch=0` + crc32c alarms and repairable
  only by the custodian — a real, bounded harm, deliberately not hand-waved as "litter";
  (b) watcher outage or finality stall ⇒ tier-2 brokered access degrades fail-closed; tiers
  1/3 unaffected;
  (c) the public mirror ⇒ the one plaintext path — gated on the anchored visibility marking,
  one-way once written, de-publish is a custodian runbook;
  (d) a compromised runtime SA ⇒ junk into its own prefix + advancing its own books only;
  blast radius is the app, bounded by the chain ACL as before — plus shared-bucket
  availability/cost exposure (§3), bounded by custodian monitoring/quota;
  (e) **metadata side-channels**: the seal hides content, not object size/count/timing —
  sealed live-segment sizes leak bitrate/activity to anyone who can HEAD them; where activity-
  hiding matters, pad or bucket segment sizes, and keep `get` strictly prefix-scoped.

## 10 · Build plan — what exists, what to build (the implementation session's worklist)

**Already built (do not rebuild):**
- #184 A: `durable_backend_factory` / `push_to_master` / `verify_present` write-gate;
  `anchor_with_rebase` (pinned-base CAS + retry); `wait_for_index_root`.
- #184 B: `content/index_refresh.py` (`project_delta`, `refresh_tree`), `refresh_paths` across
  repository impls, watcher `on_refresh` + `make_index_refresher`.
- The tier-2 broker: `/authorize-request` + `/authorize-write`, signed-URL minters,
  `HttpGatewayBackend` (+ durable `put=`); `build_stack` cloud mode (`CloudObjectStoreBackend`
  over `gs://` + per-book prefixing).
- kilai/gitbook `vcs_commit` objects (`tree_kuri` + `parents` + author/message —
  the fields §6 *extends* with the from→to transition and manifest, not a new invention);
  `update_custodian_metadata` already carries `commit_kuri`.

**To build, in leverage order:**
1. **The channel-ACL table** (index + watcher duty №2), per the §5 hardened spec:
   **storage-key subscription at finality** (state, not event decode), fail-stop cursor
   (halt+alarm on anything undecodable), persisted table+cursor with transactional apply,
   **both** lag gauges (`finalized_head − cursor` and `chain_head − finalized_head`) wired to
   fail-closed authorize, `force_resync` as deterministic re-derivation (authorize fails closed
   during it). *Removes the per-request chain query — the measured bottleneck — for every
   tier-2 caller of every app.*
2. **The action-log commit**: a session action-log primitive (`add/update/delete` records,
   **all nondeterministic fields pinned at record time**); `anchor_with_rebase` gains a
   replay-driven mode (`replay(action_log, base)` in place of the opaque `refile`) that
   **errors on merge-unsafe conflicts** (ancestor-deleted, type-conflict) rather than silently
   merging; commit-summary standardization (extend `vcs_commit` with from→to + manifest;
   pushed **beside** the tree, presence-gated with the closure, attested via `commit_kuri`);
   the gate pinned to the final closure inside the lock (compose with #184's `verify_present`;
   `ifGenerationMatch=0` checksummed PUTs recording size+crc32c; the crc32c *comparison* in the
   gate as the recommended hardening).
3. **The append-only shared store**: the custom create+get role; per-app prefix conditions
   (trailing-slash-audited); the **reachability-computing orphan GC** with its grace window
   (lifecycle age-rules only for born-ephemeral prefixes); per-prefix storage/request
   monitoring + cost alerting; the `<app>/<book>/…` layout for new apps; provisioning wiring in
   `create_app`/`commission_infra_for_app` (grant the app SA its prefix at app creation).
4. **Tier-1 runtime cut-over (loops as the worked example)**: the loops worker's stack moves
   from `HttpGatewayBackend` to direct cloud-mode against its prefix (long-lived scoped SA;
   on Cloud Run, workload identity); anchors CAS the chain over any RPC; the index leaves its
   hot path entirely.
5. **The public plane**: `gs://<deployment>-public` + CDN; the runtime's public-mirror writer
   **gated on the anchored, signed visibility marking** (fail-closed); `allUsers` = get-only,
   never list; the one-way-door rule enforced at the writer (visibility decided before the
   first public byte; transition recorded); the custodian de-publish runbook (delete + CDN
   purge).
6. **Watcher + infra liveness (the custodian's infra watch)**: health/lag monitoring for the
   (now two-duty) watcher — both §5 gauges; `force_resync` operator command; and **chain-RPC
   usage monitoring with elastic scale-up/scale-down of the RPC pool** (per-node connection/
   request-rate/latency gauges → provision or retire RPC servers; tier-1 shifts app I/O onto
   this pool, so it is the design's one actively-scaled resource). Lives with the custodian's
   existing service-health loop (arann), alongside — not inside — the index watcher.

Built separately, NOT from this worklist: the §8 session pattern — settled (18 s cadence,
databooks only), with its own build plan in
[app-session-write-pattern.md](app-session-write-pattern.md). Rejected by design: any
per-app-bucket provisioning; persistable-style eventual chain sync; the optional alarm-only
divergence monitor (§5 — noted, not designed in).

## 11 · loops, mapped (the worked example)

| loops path | tier | after this design |
|---|---|---|
| go-live / append / signup anchors | 1 | direct prefix I/O + chain CAS over any RPC — no index, no authorize-per-object, the §1 failure class gone |
| public stream viewers | 3 | CDN over the public mirror (runtime writes cleartext segments + m3u8 at ingest, gated on the anchored public marking) — no index, no media decrypt, scales to fanout |
| granted (non-public) streams | 2 | index-brokered signed URLs, ACL from the watcher table — the full permission cycle, warm and O(1) |
| accounts book | 1 (runtime only) | direct sealed I/O in loops' prefix; never publicly served |
| mac streamer (client) | — | pushes segments to the runtime as today; client source lives on its code book (ch17) |

---

*Decisions recorded 2026-07-09 from the design conversation. Amendments to note explicitly:
the earlier per-app-bucket draft (and its book→bucket index routing) was **rejected** for the
two-shared-bucket model; the ACL-table's periodic resync backstop was **rejected** for the
finalized-cursor state-machine model; the runtime gateway-with-retry hardening (ch15
`8863e58d`) remains a stopgap until build item 4 lands.*

*Review round (same day, three lenses — security adversary / codebase-consistency /
decision-fidelity): the commit-summary moved from in-tree to beside-the-tree + chain-attested
(self-reference fix); the ACL watcher pinned to storage-key subscription with a fail-stop
cursor and a second lag gauge for finality stalls (the per-request fallback read was deleted);
orphan GC changed from lifecycle age-rules to a reachability-computing custodian sweeper with
a grace window; creates gained `ifGenerationMatch=0` + crc32c alarms (the prefix-typo risk
recharacterized as targeted denial, not litter); the public mirror gained the anchored-
visibility gate and the custodian de-publish runbook; merge-safety and record-time-pinned
nondeterminism stated precisely; optimistic-ACK constraints added; integrity claims scoped
(transit vs kuri-binding); metadata side-channels and the public existence-oracle noted;
`post_processing` demoted to worth-considering; the files/objects physical split and the
migration stance marked as proposals; CAS and R3 glossed.*

*Session-pattern round (2026-07-09, later): §8 gained the group-commit session pattern —
windowed multi-author action-log sessions, runtime-signed batch commits, coordination-free
windowed session names, an event-driven task-fired committer (no resident loops;
GCP/Cloud-Tasks dependence accepted for web-accessible apps), session-overlay reads, the
recovery table — and its generalization to every public write lane (the landing/fulfillment
split, watcher-woken processing, the spool upgraded to durable GCS scratch). SETTLED same day:
**W = 18 s fixed; databooks only (codebooks exempt — single-author, non-contentious)**; the
adaptive singleton-commit deferred as a non-v1 refinement; build handed to
[app-session-write-pattern.md](app-session-write-pattern.md) on another machine.*
