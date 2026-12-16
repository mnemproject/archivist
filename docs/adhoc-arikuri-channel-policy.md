# Ad-hoc arikuri channel policy — the single-write commit

> A per-channel on-chain policy flag, `adhoc_arikuri_allowed`, that lets a channel reject any arikuri
> added outside the root-commit structure. On a channel where it is `false`, a commit collapses from
> four chain-writes to **one**: a single `channel_custodian_metadata_updated` that writes the new root
> and the commit object as arikuris itself, CAS-guarded on `from_kuri`, with no commit-thread lock.
> The chain's compare-and-swap on `from_kuri` is the only mutex the commit needs.

## Motivation

Today a commit on any channel is **four extrinsics** (`services/bootstrap/bootstrap/stack.py:1264-1279`):

1. `request_commit_lock` → `channel_custodian_metadata_commit_thread_lock_requested`
2. `add_arikuri(commit_kuri)` → `arikuri_added` (the commit yObj)
3. `add_arikuri(to_root)` → `arikuri_added` (the new root list-yObj — the root must itself be an arikuri)
4. `update_custodian_metadata(release_lock=True)` → `channel_custodian_metadata_updated` (CAS on
   `from_kuri` + lock release, folded)

plus the N leaf arikuris filed earlier. The lock (calls 1 + the `release_lock` half of call 4) exists
to serialize concurrent actants who each add standalone arikuris and then race to advance the root.

But `channel_custodian_metadata_updated` **already receives** `to_kuri` and `commit_kuri` as arguments
— it just doesn't write them; the client issues separate `arikuri_added` calls (2, 3) and leans on the
lock to keep the interleaving sane. The pallet already has the two kuris in hand at dispatch. If it
writes them itself, and the channel forbids any *other* (ad-hoc) arikuri, then:

- there is no standalone `arikuri_added` entrypoint left to race → **the lock is unnecessary**; the
  `from_kuri` CAS is the mutex.
- calls 1–4 collapse into a single call 4.

This is not only fewer extrinsics. It is a **security tightening**: content arikuris can only enter a
commit+root-only channel *bundled with a root advance that CAS-checks against the live head*. It
structurally kills the `anchor-stale-base-clobber` class and the "delegated-ingress pushes a bare
arikuri" surface in one move — there is no bare-arikuri entrypoint to abuse.

It also promotes an existing *advisory* policy to an *enforced* one. `channel_config`
(`services/physical/physical/channel_config.py`) already carries `protected_main: bool`, but its own
header says it is **advisory, NOT chain enforcement** — the chain does not stop an actant from CASing
main. `adhoc_arikuri_allowed` is the first channel policy the **pallet** enforces at dispatch — the
wall re-checked at decision time, not merely authored (the `xenum-walls-enforced-at-match-time`
principle, applied at the pallet layer).

## The flag: a native `ChannelInfo` field

`adhoc_arikuri_allowed: bool` is a **new native field on the `ChannelInfo` struct**, alongside
`custodian_metadata` and `functional_metadata`. Native `bool`, **not** a value stashed behind
`functional_metadata`:

- `functional_metadata` is an `Option<Kuri>` — a pointer to an off-chain sealed object. Gating
  `arikuri_added` on it would force the pallet to dereference and decode a kuri that lives in the
  content store, off-chain, on every write. The pallet cannot do that.
- A native `bool` is read directly from the same `ChannelInfo` load the pallet **already** performs to
  check the actant set. The policy check costs zero extra storage reads.

### Setter

A new extrinsic, `channel_adhoc_arikuri_policy_set{channel_id, allowed}`, **custodian/configurator-gated**
— mirror the gate on extrinsic 19 (`channel_functional_metadata_updated`). Because only the
custodian/configurator can write it, an *actant* committing through the folded call can never
self-flip the channel to reject other writers. Flipping the policy is its own call, not a side effect
of a commit.

## The two commit calls

The commit surface is **two distinct extrinsics**, not one polymorphic call:

```
// lightweight, fixed-arity — the ONLY commit a thin (adhoc=false) channel uses.
// Also usable by an adhoc=true channel when the leaves were already filed standalone.
channel_custodian_metadata_updated(
    channel_id, from_kuri, to_kuri, commit_kuri,
    commit_transaction_hash, commit_block_number, commit_size, release_lock)
  → CAS: ensure from_kuri == channel.custodian_metadata, else ChannelCustodianMetadataMismatch
  → writes to_kuri + commit_kuri as arikuris, atomically
  → advances channel.custodian_metadata to to_kuri

// batch variant — accepted ONLY when channel.adhoc_arikuri_allowed == true.
channel_custodian_metadata_updated_with_arikuris(
    channel_id, from_kuri, to_kuri, commit_kuri,
    arikuris: batch bounded by MaxArikurisPerCommit (2048),
    commit_transaction_hash, commit_block_number, commit_size, release_lock)
  → ensure channel.adhoc_arikuri_allowed, else AdHocArikuriRejected
  → CAS as above
  → writes arikuris + to_kuri + commit_kuri as arikuris, atomically
  → advances channel.custodian_metadata to to_kuri
```

Keeping these **separate** rather than one `Option<Vec>` call means the thin-channel commit is
genuinely fixed-arity and constant-weight — its benchmark does not carry the worst-case
`MaxArikurisPerCommit` storage-write bound just because it *could* have held a batch. Two calls = two honest
weight functions.

`arikuris` is the abstraction, deliberately **not** `content_kuris`: an arikuri is any attested kuri —
root, commit object, or content blob. The pallet has no content-plane knowledge and names none.

## Guards

- `arikuri_added` → `ensure!(channel.adhoc_arikuri_allowed, Error::AdHocArikuriRejected)` immediately
  after the existing actant / un-paused / un-archived checks.
- `channel_custodian_metadata_updated_with_arikuris` → same `ensure!` (reject the batch on a thin
  channel).
- `channel_custodian_metadata_updated` (plain) → **no** ad-hoc check; always valid. Writing the root +
  commit object is structural, never ad-hoc.
- `channel_adhoc_arikuri_policy_set` → custodian/configurator gate.

## The two trust models the flag selects

The flag chooses a channel's attestation model; the batch call is an optimization within one side.

- **`adhoc_arikuri_allowed = false` — root-only (thin).** A commit attests exactly two arikuris:
  `to_kuri` (root) + `commit_kuri`. No leaf is individually on-chain. Leaf integrity is proven
  off-chain by hashing down from the attested root. Standalone `arikuri_added` **and** the batch
  variant are both rejected — a channel that does no ad-hoc leaves has no batch to carry, which is
  exactly why the vector is meaningless when the flag is false. Thinnest chain footprint; "attested"
  means "reachable from the attested root."

- **`adhoc_arikuri_allowed = true` — per-blob attestation (today's model).** Ad-hoc content arikuris
  are permitted. Add them the old way (N standalone `arikuri_added`) or batch them into the commit via
  `..._with_arikuris` (bounded by `MaxArikurisPerCommit`). Same semantics as today, fewer extrinsics.
  The bound is a pure chain-capacity number — a commit's delta is a *changed-set*, unrelated to any
  folder-shard width, so the domain hands us no natural batch size (deliberately NOT anchored to the
  ~1000-entry LBFS shard limit — that bounds tree width at rest, not a delta).

## Weight

`..._with_arikuris` is a heavy dispatch — up to `MaxArikurisPerCommit` storage writes in one
extrinsic. It **must** be benchmarked so it cannot be underpriced (a batch of writes at a single-write
fee is a DoS vector), and the bound must fit inside one block's weight budget; as built, the declared
weight already scales with the ACTUAL batch length (FRAME weight closures see the args). The plain
call's weight is constant. `MaxArikurisPerCommit` never caps what a channel can commit: an oversized
delta spreads its leaf writes across extrinsics (standalone or several non-root-advancing batches),
then advances the root ONCE — never several CAS steps through invented intermediate roots.

## Migration — additive, default `true`

Adding a field to a stored struct requires an `on_runtime_upgrade` migration (or a `Default`-backed
decode) so every *existing* channel materializes the field. **Default `true`.** Existing channels keep
accepting ad-hoc arikuris; behavior is unchanged on upgrade. Omitting this bricks reads for every
channel — old `ChannelInfo` bytes fail to SCALE-decode — the pallet-level form of the
`deployed-artifact-drift` stale-decode trap.

This default is **load-bearing for the rollout ordering below**: because a freshly-upgraded pallet
still accepts the old four-write client (every existing channel reads `adhoc_arikuri_allowed = true`,
so `arikuri_added` is still admitted), the chain upgrade can *precede* the client adaptation. No
flag-day, no coordinated cutover.

## Client-side changes (mnem-archivist)

- `services/mnembook/mnembook/client.py` — add `set_adhoc_arikuri_policy(channel_id, allowed, *, signer)`
  and `update_custodian_metadata_with_arikuris(...)` wrappers, mirroring the existing
  `update_custodian_metadata` (`client.py:411`) and `set_functional_metadata` (`client.py:323`).
- `services/bootstrap/bootstrap/stack.py` — the `anchor_book*` family branches on the channel's
  policy: `adhoc=true` → today's path; `adhoc=false` → the single `..._updated` call (no lock, no
  standalone leaf arikuris). All existing entry points (`anchor_book`, `anchor_with_rebase`,
  `anchor_actions`, `anchor_book_delta`, `anchor_actions_delta`, `anchor_window`) sit behind this, so
  callers do not change. The verify-before-CAS re-read and the constructive-transition gate
  (`docs/anchor-concurrency-audit.md`) are preserved on both paths.

## Rollout sequence

The change is additive and backward-compatible, which is what makes this orderable rather than a
flag-day. Each step is unblocked by the default-`true` migration above.

1. **acme testnet first.** Sudo runtime upgrade + pallet migration on the active-dev chain
   (`acme-testnet` runs the live dev checkout). Prove the migration decodes every existing channel,
   the two commit calls behave, and a thin channel round-trips. This is the proving ground; nothing
   downstream moves until it satisfies.
2. **Upstream to Metarium.** Land the pallet change in the `MetariumProject/Metarium` fork once testnet
   is satisfactory. This is the canonical source the other chains build from.
3. **Adapt mnem-archivist.** Ship the client wrappers + `stack.py` branching (above). Safe to do
   *after* the chain upgrade precisely because the upgraded pallet still accepts the pre-adaptation
   client.
4. **Roll to the other chains.** Apply the Metarium update — sudo runtime upgrade + pallet migration —
   to each remaining chain. Each is independently a no-op for existing writers until a channel's policy
   is deliberately flipped to `false`.

## `MaxArikurisPerCommit` = 2048

Chosen **2048** (decided 2026-07-11). It is a pure chain-capacity number — no domain anchor (a
commit's delta is a *changed-set*, unrelated to any folder-shard width). Derivation on the acme
testnet solochain: block budget `2 × WEIGHT_REF_TIME_PER_SECOND` = 2 s compute, `NORMAL_DISPATCH_RATIO`
75% → ~1.5 s ref_time for normal extrinsics; `DbWeight = RocksDbWeight` (read ≈ 25 µs, write ≈ 100 µs);
the `Arikuris` store is an **O(1) `StorageDoubleMap<(channel_id, kuri)>`**, so per-kuri ≈ 1 read + 1
write + amortized counter ≈ ~175 µs. 2048 × ~175 µs ≈ **~360 ms ≈ ~24% of the normal block budget** —
aggressive but under a quarter block. The pallet already ships `MaxArikurisToTransfer = ConstU32<1024>`
over the same store, so 2048 is one doubling above a proven bound.

Caveats carried forward:
- **Analytical, not a measured `frame-benchmarking` run.** Confirm the real per-kuri weight before
  mainnet — chiefly whether the pallet emits an **event per kuri** (adds weight) and the encoded
  `ArikuriInfo` size. Return **post-dispatch actual weight** so a typical small commit is billed for
  its real N, not for 2048.
- **`proof_size` is unbounded (`u64::MAX`) on the solochain**, so PoV does not bind here. On any
  parachain target `proof_size` binds and is far tighter — re-evaluate 2048 there (may force ~128–256).

### Naming note (as built)

The pallet already had a `MaxCommitSize: Get<u64>` Config item bounding the `commit_size` byte-count
scalar, so the batch bound is named **`MaxArikurisPerCommit: Get<u32>`** (consistent with the existing
`MaxArikurisToTransfer`), wired `ConstU32<2048>` in the runtime and `ConstU32<64>` in the pallet mocks.

## As built (2026-07-11) — resolved decisions

Landed as metarium **storage v5** on `acme-chain-testnet` `feat/adhoc-arikuri-channel-policy`
(spec_version 104, live + migrated + smoke-tested on channel 32); upstream PR
https://github.com/MetariumProject/Metarium/pull/8 (spec renumbered 103 for upstream).

- **Calls**: 33 `channel_adhoc_arikuri_policy_set{channel_id, allowed}`;
  34 `channel_custodian_metadata_updated_with_arikuris{…, arikuris: Vec<Kuri>}` (validated ≤
  `MaxArikurisPerCommit`); 23 reworked as designed. `transaction_version` untouched (appended calls).
- **Batch-call lock handling** (was open): call 34 requires NO lock — the CAS serializes the root
  advance; it honors `release_lock` only for the signer's OWN lock, so a lock-free batch writer can
  never clear a legacy locked writer's hold mid-flight. A concurrent locked writer simply loses the
  CAS and retries.
- **Empty-kuri wall** (discovered in test): pre-v5, an empty `to_kuri` could never commit because ""
  was never an arikuri (`ArikuriNotFound`). Now that call 23 writes its own kuris, that accidental
  wall is explicit: `EmptyKuriRejected` for an empty `to_kuri`/`commit_kuri`/batched arikuri. Only
  `from_kuri` may be empty — the first-anchor sentinel.
- **Idempotency split**: the per-kuri writes are idempotent (already-present → no-op, incl. batch
  overlap with standalone-filed arikuris); the `from_kuri` CAS stays a HARD failure
  (`ChannelCustodianMetadataMismatch`) — a stale-base re-drive lands nothing (verified live).
- **Manual `Default` for `ChannelInfo`** with the flag `true`: a derived `bool::default() = false`
  would silently construct commit+root-only channels.
- **Pause semantics preserved**: call 23 demands un-paused/un-archived only when it would actually
  INSERT a kuri; call 34 always (it is a bulk write).
- **Migration hardening**: `migrate_to_v4` now iterates via a v4-shape `storage_alias` so a below-v4
  chain cannot hit undecodable channels mid-chain-of-migrations.
- **Errors added**: `AdHocArikuriRejected`, `MaxArikurisPerCommitExceeded`, `EmptyKuriRejected`.

## Commit summaries — the committer's account (and the v2.2.0 YIP)

Every custodian-metadata update SHOULD carry the committer's plain-text account of what it does.
Interim (shipped): `build_commit(summary=…)` lands it in the commit yObj's `description` (the commit
yType's top level is closed). The DESIGNED destination is a dedicated, git-PR-like **`summary`
object** — commit yType **v2.2.0**, to be proposed via yettagam-yip-governance:

```json
"summary": {                       // optional at the top level
  "title": "<one-line imperative subject>",     // required within the object; git's subject line
  "body":  "<motivation / what+why, plain text>",   // optional, multi-paragraph
  "refs":  ["request:<uuid>", "pr:<n>", "…"]        // optional: what this commit acts on —
}                                  // request-book uuids first (the governance audit trail)
```

`refs` is the piece that makes it more than prose: a commit fulfilling a request-book ask cites the
request uuid, so the request loop's audit trail closes object-to-object with no database. After the
YIP lands + re-mirrors, `build_commit(summary=…)` accepts the object form (a bare string stays valid
as `{title}`), and the skills' guidance moves from `description` to `summary`.

## Open items

- **Commit yType v2.2.0 YIP** (the `summary` object above): propose → validate → merge → deploy →
  re-mirror into `services/content/content/schemas/yettagam/commit.ytype`, then switch
  `build_commit` + the skill guidance to the dedicated field.
- **frame-benchmarking** the new/reworked calls (inline weights for now; the batch call's declared
  weight scales with actual batch length). Recommended before any chain flips a hot channel to
  commit+root-only at scale.
