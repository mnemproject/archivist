# Channel commit policy — granularity × checkpoint × write-model

> The successor to the v5 `adhoc_arikuri_allowed` bool (`docs/adhoc-arikuri-channel-policy.md`): one
> on-chain `ChannelCommitPolicy` struct per channel — **what** gets individually attested
> (`granularity`), **who** may advance the root (`authorized_committer`), and **how stale** the anchor
> may run (`max_anchor_lag`) — plus an in-book `/policy/commit` yObj for the operational residue
> (checkpoint cadence, path overrides, PR workflow). The chain stays the sole source of truth; the
> book carries what is pending; the index only serves. The `from_kuri` CAS remains the only wall a
> commit needs — every mode below preserves it.

## Motivation

v5 (`adhoc_arikuri_allowed`, storage v5, live) made the commit's trust model a per-channel choice —
but a **binary** one, and only along one axis. Books actually choose along three independent axes:

1. **Granularity** — how much of the tree's internal structure is individually anchored on-chain.
   The commit yObj already carries the full manifest off-chain (`documents[]` per leaf, `changed[]`
   per folder, `previous_commit_kuri` chaining — `commit.ytype`), so every tier is *verifiable*;
   the tiers differ only in what is *individually on-chain queryable/attestable*.
2. **Checkpoint** — how often the book's commit chain is anchored to the chain. Per-update anchoring
   is the wrong default for high-write books (loops stream segments, kodi device drains); a
   checkpoint policy anchors once per N commits / T seconds without losing verifiability.
3. **Write model** — every-actant (optimistic, CAS-raced) vs single-committer (one address advances
   the root; everyone else files a `pull_request`). The git model: open object store, protected
   branch.

The axes compose: `checkpoint > 1` **requires** single-committer (two writers extending pending
chains off-chain would fork with no wall until anchor time). Granularity is orthogonal to both.

## The three granularity tiers (plus legacy)

| variant | call 18 standalone | call 34 batch | call 23 plain | declared promise (verifier-checked) |
|---|---|---|---|---|
| `Minimal` | ✗ | ✗ | ✓ | root + commit only (v5's `false`) |
| `Content` | ✗ | ✓ | ✓ | every changed leaf rides the batch |
| `Detailed` | ✗ | ✓ | ✓ | changed leaves + folder list-yObjs ride the batch |
| `AdHoc` | ✓ | ✓ | ✓ | none — legacy, no completeness promise (v5's `true`) |

Three genuinely distinct **dispatch** behaviors (`Minimal` / `Content`+`Detailed` / `AdHoc`);
`Content` vs `Detailed` differ only in the declared promise. Two things the pallet deliberately does
NOT do, and verifiers must own:

- It cannot check batch **completeness** (kuris are opaque; the pallet has no tree knowledge).
  Completeness against the declared tier is `verify_book`'s job (below).
- It cannot tell a leaf from a folder-list yObj. The `Content`/`Detailed` distinction is a
  custodian-signed promise, enforced by audit, recorded by dispatch admission only.

`Content`/`Detailed` reject standalone `arikuri_added` (call 18): on a disciplined channel every
attestation rides a commit — the standalone entrypoint is the legacy loophole, and closing it extends
the v5 security argument (no bare-arikuri surface) to per-blob channels.

**Granularity is also a privacy ladder.** Commit yObjs live sealed in the book; only kuris go
on-chain. But on `Content`/`Detailed` channels every leaf kuri is a permanent, public, per-item
commitment — item count, write timing, per-item existence survive even a later `removed` (arikuris
are append-only). `Minimal` keeps the public surface to root+commit; checkpointing additionally
coarsens traffic analysis (one anchor per window instead of a per-write public heartbeat). Present
the ladder as verifiability↑ / privacy↓ when a book picks its tier (messenger inboxes want
`Minimal`; a compliance archive may want `Detailed`).

**Default: `Minimal`.** The cheapest, most private tier, on the fixed-arity lock-free call — and the
manifest keeps it fully verifiable. `Content`/`Detailed` are opt-in for books that need per-item
on-chain lookup, per-item attestation, or standalone existence proofs.

## On-chain: `ChannelCommitPolicy` (storage v6)

Replaces the v5 `adhoc_arikuri_allowed: bool` on `ChannelInfo`:

```rust
pub struct ChannelCommitPolicy<AccountId> {
    pub granularity: Granularity,                 // Minimal | Content | Detailed | AdHoc
    pub authorized_committer: Option<AccountId>,  // None = every-actant (the Option IS the write-model enum)
    pub max_anchor_lag: Option<u32>,              // blocks; None = unbounded. Alarm-enforced, not dispatch-enforced.
}
```

Design notes, in the spirit of the v5 native-bool argument:

- **Native struct field**, read off the same `ChannelInfo` load the actant check already performs —
  zero extra storage reads at dispatch.
- **`authorized_committer` is the write-model enum.** A separate `write_model` field alongside the
  address would admit an impossible state (`SingleCommitter` + `committer: None`). One field, both
  facts. It can be a **multisig or proxy account** — a maintainer group with threshold approval, no
  pallet work.
- **`max_anchor_lag` is the custodian's policing bound for checkpointing books.** The chain cannot
  enforce liveness (it can't reject an anchor for arriving *late* — anti-productive — nor force one
  to be submitted). The bound is a custodian-visible commitment the content-plane watcher alarms
  against (`integrity_alarms` — the existing PR #192 surface). `None` default costs nothing.
- Checkpoint **cadence** (`every_n_commits` etc.) is deliberately NOT on-chain: parameters not
  enums, operationally tuned, dispatch-unenforceable. Only the bound goes on-chain.

### Setter

Call 35, `channel_commit_policy_set{channel_id, policy}` — **custodian/configurator-gated**, the
call-33 gate exactly. One event carrying old+new policy: the committer's watcher reacts to a
mid-window flip with flush + policy re-read (reactive flush-before-flip, below). Call 33
(`channel_adhoc_arikuri_policy_set`) survives as a compat shim: `allowed=true → AdHoc`,
`allowed=false → Minimal`. `transaction_version` untouched (appended call; 33's semantics preserved).

### Guards

- `arikuri_added` (18) → `ensure!(granularity == AdHoc, AdHocArikuriRejected)`. (Tightened vs v5:
  `Content`/`Detailed` reject standalone too. No behavior change on migration — no channel is
  `Content`/`Detailed` until deliberately set.)
- `channel_custodian_metadata_updated_with_arikuris` (34) → `ensure!(granularity != Minimal,
  AdHocArikuriRejected)`.
- `channel_custodian_metadata_updated` (23), call 34, **and the lock request (call 1)** →
  `ensure!(committer.is_none() || origin == committer, NotAuthorizedCommitter)`. Guarding the lock
  request too keeps the legacy path consistent on pre-retirement chains.
- Call 35 → custodian/configurator gate.

### Why a field and not the lock

The commit-thread lock cannot carry the committer role: call 34 ignores other holders entirely
("honors `release_lock` only for the signer's OWN lock" — v5 doc §as-built) and `Minimal` channels
never touch it, so a permanently-held lock blocks nobody on the modern paths. Beyond enforcement:
the client's release-on-any-failure discipline would silently drop a permanent hold (then it's a race
to grab the role); `force_release` is sudo-composed — the wrong authority for custodian-channel
governance (a field reassigns via call 35, custodian-gated); and "who is the committer" should be a
storage read, not "who happens to hold a mutex". The lock stays what it is — a transient mutex for
the legacy path — and in single-committer mode it becomes committer-private automatically via the
guard above.

### Migration — v5 → v6, additive in spirit

`on_runtime_upgrade`: `adhoc_arikuri_allowed == false → Minimal`, `true → AdHoc` (NOT `Content` —
existing channels never made the completeness promise; verifiers must not start holding them to it).
`authorized_committer = None`, `max_anchor_lag = None`. Every existing channel's dispatch behavior is
**bit-identical** post-migration, so the chain upgrade precedes the client adaptation with no
flag-day — the same load-bearing ordering as v5. Manual `Default` (`AdHoc`, `None`, `None`) so a
derived default can never construct a silently-restricted channel. Client compat:
`channel_adhoc_arikuri_allowed()` derives `granularity != Minimal`, so `_chain_commit_root`'s
existing routing (`stack.py:777`) works unmodified while callers migrate to the struct reader.

## In-book: the `/policy/commit` yObj

The operational residue lives **in the book it governs**, at a well-known path, as a book-local yType
(graduate via YIP if it generalizes):

```jsonc
{
  "granularity": "minimal | content | detailed",     // declaration; chain enum is authoritative
  "checkpoint": {
    "every_n_commits": 1,          // 1 = per-update anchoring (default)
    "every_seconds": null,         // OR time-based; whichever fires first
    "max_unanchored_bytes": null   // burst guard; whichever fires first
  },
  "path_overrides": [                                 // client-side batch filtering only
    { "prefix": "/legal/",   "granularity": "detailed" },
    { "prefix": "/scratch/", "granularity": "minimal" }
  ],
  "pr": { "request_book": "<uuid>", "auto_merge_fast_forward": false }
}
```

- **Same channel, deliberately.** Editing `/policy/commit` rides the book's own commit thread, so
  policy changes and content commits are **totally ordered** — "which policy governed commit #47"
  has one answer. A kilai clone carries its own policy history (self-containment / rebuildable-from-
  origin). The inventory book may mirror it as provenance (what the custodian assigned at
  provisioning) but is never consulted for audit.
- **Flush-before-flip is the mechanism, not a rule**: the commit that lands a policy edit forces an
  immediate anchor. That anchor is the boundary — old policy before, new after. Bootstrap: no
  `/policy/commit` yet ⇒ defaults (`minimal`, checkpoint 1).
- **Chain-side flips flush reactively**: the call-35 event → watcher → committer flushes + re-reads.
  A checkpointing committer whose channel is flipped mid-window has its next call-34 batch rejected
  at dispatch (safe — nothing lands); recovery = re-read policy, re-anchor per the new rules.
- **Actant-editability is accepted**: in-book paths have no per-path ACL, but everything
  trust-relevant lives behind the call-35 gate; what remains (cadence within the on-chain bound, PR
  config) is no more abusable than not-anchoring already is. On single-committer books it's moot.
- `path_overrides` filter the **client-side batch assembly** only (which leaves ride `arikuris` in
  `_chain_commit_root`); path strings never go on-chain.
- **Composition rule (client-enforced)**: `every_n_commits > 1` or `every_seconds` set ⇒ the channel
  must have `authorized_committer` set. The client refuses to open a checkpoint window otherwise.

## The per-commit policy stamp (commit yType v2.3.0, YIP-0020)

Policies change mid-history; a verifier walking the chain years later must know which rules governed
each commit without replaying the policy thread. Each commit records the policy it was built under.
(As-built: the summary object shipped first as v2.2.0/YIP-0019; the stamp + `commit:<kuri>` refs
shipped together as **v2.3.0/YIP-0020** — the 2.2.0 schema was already strict-closed, so the stamp
needed its own version.)

```json
"policy": { "granularity": "minimal", "checkpoint_n": 1, "write_model": "every_actant" }
```

Stamp = audit authority (offline-auditable — a kilai clone without chain access reads the rules off
the commit); `/policy/commit` = the instruction; chain struct = the wall.

## Checkpoint anchoring

Decouples "commit into the book" from "anchor to the chain". Each write still produces a commit yObj
chained via `previous_commit_kuri`; the committer just doesn't call `_chain_commit_root` every time.

**Triggers** (any, whichever first): `every_n_commits` reached; `every_seconds` elapsed;
`max_unanchored_bytes` exceeded; the pending `leaf_kuris` union would exceed `MaxArikurisPerCommit`
(2048) — checkpoint early rather than ever taking the legacy path; a `/policy/commit` edit
(flush-before-flip); an explicit flush.

**The anchor call**: one `_chain_commit_root` — `from_root` = last **anchored** root, `to_root` =
current root, `commit_kuri` = current head, `leaf_kuris` = union across the window (per
granularity), `commit_size` = summed `size_delta_bytes`. Intermediate commits stay reachable via
`previous_commit_kuri`; content stays reachable-from-root. Chain writes drop to O(1/N).

**The pending-head record** — the one new persistent artifact. The chain no longer carries the
freshest head, so the store must: a small mutable, committer-signed record beside the outbox pointing
at the latest pending commit kuri. It is the local CAS point (the committer's self-serialization —
one commit pipeline per book; advance it atomically) and the recovery source. Index rebuild and
lane-2 catch-up read it; without it a rebuilt index finds the anchor but not the tail.

**Finality, not inclusion**: the committer's local anchored-head advances only on **GRANDPA
finality**, and checkpoint recovery re-reads `channel_commit_head` from chain rather than trusting
local state (the existing discipline — `client.py:557`). An included-but-reorged anchor otherwise
survives a whole window as a stale base and hard-fails the next checkpoint confusingly.

**Crash recovery**: chain gives the trusted base (anchored root), the store gives the tail (walk the
pending chain forward from the anchor to the pending-head record, verifying committer signatures).
Content-addressed ⇒ re-anchoring after a crash is idempotent.

**The truth model** (what checkpointing does and does not change):

- **Chain — source of truth, unchanged.** Anchored = final, globally ordered, irreversible.
- **Book — the interim carrier.** Pending commits are committer-signed claims (commit v2.1.0
  `signer`/`signature`): attributable, non-repudiable, content-addressed — and **revocable**. The
  window is precisely the committer's revocable zone (git: unpushed local commits; the anchor is the
  push to the protected branch).
- **Index — a projection, always.** Authoritative for nothing, rebuildable at any moment.
- The window is a **durability-exposure knob**, not just a cost knob: between checkpoints the chain
  cannot attest what the store silently loses (the durable-write-guard class). Per-commit
  durable-write verification becomes MORE load-bearing under checkpointing; N/T/bytes are bounds on
  unattested exposure, chosen per book value, bounded by the custodian's `max_anchor_lag`.
- **Default stays `every_n_commits: 1`** — chain truth per update, no gap. Books whose writes must
  be individually irreversible the moment served (request books, inventory) never leave it.

## The index under checkpointing — two heads

```
serving_head   — latest book commit ingested (may be pending)
anchored_head  — latest finalized chain anchor
invariant      — anchored_head is an ancestor of serving_head (else: divergence)
```

- **Lane 1 (write path, exists)**: content writes already go through the master index; each pending
  commit's `documents[]`/`changed[]` applies incrementally (the `cascade_delta` touched-paths shape).
  Advances `serving_head`; never waits for an anchor.
- **Lane 2 (watcher, repurposed)**: the anchor event's refresh becomes **reconcile** —
  (a) anchor ∈ serving history → flip finality markers, verify root vs store (existing check);
  (b) anchor ahead of `serving_head` → burst catch-up (the fallback lane for store-direct writers);
  (c) anchor **not on** serving history → divergence: the committer exercised the revocable zone.
  **The chain wins, unconditionally** — rebuild the projection from the book at the anchored root,
  quarantine the orphaned pending tail for audit, log that served-pending state was revoked.
- **Alarms re-thresholded**: `serving_head > anchored_head` is *healthy* on a checkpointing channel.
  Alarm on: anchor lag > the channel's `max_anchor_lag`; divergence; anchored root failing store
  verification (the existing `RefreshIntegrityError`). A verifier checking per-update invariants
  against a checkpointing book reports clean while missing everything — the false-all-clear class —
  hence `verify_book` below.
- **Reads**: hot by default (`serving_head`), tagged `anchored: false` + `verified_as_of: <root>`
  when resolved past the anchor. Strict readers (`?at=anchored`) resolve by LBFS walk from the
  anchored root — on-demand, not a second materialized projection (strict reads are rare;
  materializing later is a pure optimization).
- **Ingest order**: apply a commit only if `previous_commit_kuri == serving_head`; else hold and
  fetch the parent. Per-book serialized ingest makes racing deliveries harmless.
- **ACL untouched**: grants are extrinsics, not commits — event-gated ACL apply keeps working
  per-block regardless of anchor cadence.

## Contention

The `from_kuri` CAS is the only wall, in every mode — a raced writer surfaces
`ChannelCustodianMetadataMismatch`, never a clobber (`stack.py:801`). Corruption is impossible;
contention is purely a resolution question, and resolution follows the write model:

| scenario | wall | resolution |
|---|---|---|
| every-actant, disjoint paths | CAS | `anchor_with_rebase` (`stack.py:1373`): rebase to live root → `refile()` re-applies the delta → CAS base pinned to the rebased root → bounded retry. Both land. |
| every-actant, same path | CAS | LWW on the tree — structural, not semantic; both commits stay in history. Semantic conflict detection = the case for single-committer. |
| every-actant, retries exhausted | CAS | HALTED → surface retryable or **convert to `pull_request`** (per the docstring). Repeated HALTs on a channel = the signal to set `authorized_committer`. |
| spool drains (can't refile) | CAS | pin `from_root` at rebase time, settle retryable on HALT (`drain_chain_writes` B#3b). Unchanged. |
| single-committer, two pushers | pallet guard | queued, not raced: the request-book processor serializes filings into the numbered PR queue; merges are serial; stale-base PR-2 → reconcile-by-merge (the kilai rule) or bounce for a fork refresh. |
| committer vs itself | pending-head record | one commit pipeline per book (the outbox/spool is the serializer; the pending-head advances atomically). |
| checkpoint window | (none needed) | single-committer by rule; the checkpoint anchor's CAS cannot lose. |
| legacy pre-v6 | commit-thread lock | pessimistic; `AlreadyLocked` absorbed as a retry attempt; sudo `force_release` for a dead holder. |

## Single-committer workflow — PRs, notification, liveness

- **Every non-committer push takes the PR route** (kilai fork → push → `pull_request` in the request
  book — the approved kilai-treebook design's request kind, today the conflicted-push fallback,
  widened to the norm on single-committer channels). Merge = reconcile-by-merge, never a clobber.
- **No new watcher**: filing a PR is a commit on the request book's channel → chain event → the
  arann chain-listener's `watch_subscription` → the committer's `mnem-request-loop` presents the
  pending `pull_request` at the operator-approval seam.
- **Auto-merge** only under a committer-authored `decision_policy` rule (e.g. clean fast-forwards —
  no root divergence since fork base); anything needing reconcile holds for human review. Consistent
  with the never-auto-sign-except-operator-rule invariant.
- **Correspondence carries the discussion, not the signal**: a `message` with `in_reply_to` threads
  human context onto the PR, delivered to the pusher's principal book as usual.
- **Liveness**: `pull_request`s pending past a threshold → the request loop files a ch4 message to
  the custodian (the existing infra-loop escalation surface), who reassigns via call 35.
- **Separation of powers, stated**: the committer field restricts only the root/commit-thread
  advance. On `AdHoc` channels other actants keep `add_arikuri` — attest objects, can't move the
  ref. (Refines the ACL model: actant = read+write-objects; committer = advance-ref.)

## Oversized commits — split, don't lock

A > 2048-leaf batch used to fall back to the legacy **locked** path. The cleaner degradation
(BUILT — step 5, `Stack._split_commit_root`): split into k chained commits, each ≤ 2048,
each a lock-free CAS-atomic call 34, the last carrying the final root — honest intermediate commits,
not invented roots (each is a real commit yObj in the chain). That removes the last reason a v6
chain takes the lock: the lock becomes pre-v6-only, calls 1/2 deprecatable in a future runtime.

**Step-6 live verification (`ops/live-loadtest-<tenant>.py --stage split`, spec 105).** The
intermediates hold the base with `from_kuri == to_kuri`, so two pallet behaviours must be confirmed
on-chain, not assumed — the smoke asserts both; the client is built for the answers the fake models:

- **No-op root move accepted (CHECK 1):** a call 34 with `from_kuri == to_kuri` passes the CAS (the
  base is still current) and re-writes the base root's arikuri idempotently. If it were *rejected*,
  split-don't-lock's intermediates would not be viable — the smoke fails loudly with that remedy.
- **Head advances on the no-op call (CHECK 2 → finding F1):** such a call 34 advances the
  commit-thread head. So a **partial-split crash** on the final root-advancing call leaves an
  intermediate as the head; a re-drive that read the raw head rebuilt the caller's commit (and thus
  every reseeded intermediate) off it → the final root + leaves always land, but **orphaned
  intermediate commit yObjs would accrue unbounded across retries** (no data loss, a storage leak).
  Closed by pinning every split-capable caller to `Stack._stable_commit_head`, which walks the moved
  head back past the leftover no-op-root intermediates (`root_kuri == from_root_kuri`) to the last
  root-advancing commit — so `previous_commit_kuri`, the caller commit, and every slice rebuild
  byte-identically and the re-drive re-lands the *same* intermediates idempotently. Regression:
  `test_split_redrive_after_final_call34_crash_reuses_intermediate_commits`. (If CHECK 2 finds the
  head *does not* advance, the pin is a harmless no-op and the concern is already moot.)
- **Batch headroom (LOW-1):** call 34 writes the commit yObj + the new root as arikuris *on top of*
  `arikuris`; if they count toward `MaxArikurisPerCommit` a batch of exactly the bound overflows by 2.
  Both the single-batch fit check and the split slice size reserve `COMMIT_ROOT_HEADROOM = 2` — safe
  whether or not they count (never wrong; ≈0.1% spare). `--stage split --cap-probe` confirms whether
  the reservation is load-bearing or spare insurance.

**Known limitations (bounded, by design).** The k-1 intermediates sit *beside* the
`previous_commit_kuri` chain: the final commit's `previous_commit_kuri` is the pre-split head, not the
last intermediate (so `walk_commit_chain`/`verify_book`/`reconcile`, which walk from the head, carry the
full promise on the final commit and never need an intermediate). Two consequences:

- **Off-chain vs on-chain residue.** Because they're off the walked chain, orphaned intermediate commit
  *blobs* (from a pre-fix crash, or a contention rebase below) are **not** in `orphan-gc`'s live set and
  are reaped after its grace window — self-cleaning. Their commit-kuris recorded as **on-chain arikuris
  are permanent** (no reaper touches chain state). This is exactly why the F1 pin matters: it stops
  *permanent on-chain arikuri* accumulation on a crash re-drive; the off-chain part was always
  self-cleaning.
- **Concurrency mid-split.** Split-don't-lock is lock-free, so another writer can land a commit between
  a splitter's intermediates and its final call. The next intermediate (or the final) then CAS-fails
  `ChannelCustodianMetadataMismatch` and the rebase loop rebases onto the new root and re-splits — the
  abandoned intermediates from the interrupted attempt are orphaned. This residue is **bounded** (the
  per-intermediate CAS fails fast the moment the root moves, capped further by `max_attempts`) and
  **irrevocable on-chain** (you cannot retract a landed arikuri), so it is documented, not "fixed":
  off-chain reaped by `orphan-gc`, on-chain a small bounded arikuri residue that never affects
  reachable-from-root verification. Distinct from F1 (a single committer's crash re-drive).

## Verification — policy-aware or false-all-clear

(3 granularities + legacy) × (2 write models) × (checkpoint on/off) = the invariant set varies per
channel shape. Two work items:

- **One `verify_book` entrypoint** that reads chain policy + book policy and checks the RIGHT
  invariants: `Content`/`Detailed` ⇒ every manifest kuri (leaves; +folders for `Detailed`) has an
  on-chain arikuri; `Minimal` ⇒ root+commit anchored, nothing else expected; checkpointing ⇒
  "chain head == book head" is only required at a flush, staleness bounded by `max_anchor_lag`;
  pending tail ⇒ committer signatures verify. The integrity watcher and accession fixity call THIS,
  so "verified" means the same thing everywhere.
- **Extend the #204 equivalence fuzzer** to draw a random policy per case, keeping every mode's
  commit tail equivalence-checked.

## Out of scope, explicitly

- **Cross-book atomicity.** One commit = one channel. An app spanning books (loops: artifact ch15 +
  config ch16) gets happens-after by citing the other book's commit kuri in its own commit's
  `summary.refs` (`commit:<kuri>` joins `request:`/`pr:` in the v2.3.0 shape, YIP-0020). No cross-channel
  atomic anchor — don't ask the pallet for one.
- **Fee metering / dynamic batch sizing.** The 2048 bound already fits the block budget analysis
  (v5 doc); complexity with no current customer.
- **Per-path ACL in-book.** If policy edits ever need harder gating than content on an every-actant
  book, the honest fix is a chain field, not path ACLs — wait for a real need.

## Rollout sequence

Mirrors v5's, and is orderable for the same reason: the migration makes dispatch behavior
bit-identical for existing channels, so the chain upgrade precedes the client with no flag-day.

1. **acme testnet**: runtime v6 (storage migration bool→struct, call 35, guards; call 33 shim).
   Prove: every existing channel decodes; dispatch table per tier; committer guard; migration
   mapping (`false→Minimal`, `true→AdHoc`); a single-committer channel rejects a non-committer CAS.
2. **Upstream to `MetariumProject/Metarium`** once testnet satisfies.
3. **mnem-archivist client**: `channel_commit_policy()` reader + `set_channel_commit_policy()`
   (call 35) + derived `channel_adhoc_arikuri_allowed()` compat; `_chain_commit_root` reads the
   struct; granularity-driven batch assembly + `path_overrides`; the `/policy/commit` yObj + policy
   stamp; composition-rule enforcement.
4. **Checkpointing**: pending-head record, triggers, finality tracking, recovery; index two-head +
   watcher reconcile + alarm re-threshold; `anchored:`-tagged reads.
5. **`verify_book` + fuzzer extension**; split-don't-lock for oversized batches.
6. **Roll to the other chains** (mnemchain, mummai) — independently a no-op until a channel's policy
   is deliberately set.

## As built (2026-07-11) — pallet spec landed, proving pending

The chain-side enforcement is implemented and upstream:
**https://github.com/MetariumProject/Metarium/pull/9** (`feat/channel-commit-policy`,
storage v6, spec_version **105** — 104 skipped: acme + mnemchain shipped v5 as their own
104, one artifact upgrades both). 165 pallet tests green, incl. the v4→v6
chain-of-migrations proof (`migrate_to_v5` retargeted to write the v5 SHAPE via a
storage alias — required for any pre-v5 chain taking v5+v6 in one upgrade). Two
implementation notes vs the spec above: the pallet's real call indices are
`arikuri_added` = **24** and the lock request = **20** (the "18"/"1" in this doc were
client-side labels); and the committer guard is STRICT — the custodian itself is
rejected on single-committer channels and must reassign via call 35 first.
Next: acme testnet 104→105 live migration + smoke (other machine), then the
client adaptation (rollout steps 3–5), then mnemchain.

### Rollout step 1 DONE (2026-07-11, later the same day) — acme testnet live on 105

104→105 setCode landed (block `0xf4f2b540…`, sudo-signed under explicit operator
authorization; rollback blob + pre-upgrade snapshot pinned in the chain repo's
`ops/`). Migration proof clean: spec 105, Metarium StorageVersion 6, all 32
channels decode with the exact mapping (every pre-upgrade `adhoc=true` →
`AdHoc`/committer `None`/lag `None`), GRANDPA finality advancing. Live smoke
(`ops/smoke-v105.py`, scratch channel 32): 38/38 — dispatch table per tier
(Minimal rejects 24+34/admits 23; Content/Detailed reject 24/admit 34; AdHoc
admits all), `max_anchor_lag` round-trip, STRICT committer guard on 23/34/20
with the custodian itself bounced under a foreign committer, call-33 shim both
ways, `ChannelCommitPolicySet` event. Rollout step 2 (upstream) was already
merged; chain repo branch: `acme-chain-testnet@feat/channel-commit-policy`.

### Rollout step 3 DONE — client adaptation (this repo)

`channel_commit_policy()` reader (v6 struct verbatim / v5 bool derived / pre-v5
default AdHoc) + `set_channel_commit_policy()` (call 35) on the client;
`channel_adhoc_arikuri_allowed()` is now the derived compat
(`granularity != Minimal`). `_chain_commit_root` routes on the struct — with a
client-side STRICT-committer fail-fast naming the PR route, Detailed folder
riders (`folder_kuris`), and a hard refusal (not the locked fallback) for an
oversized batch on Content/Detailed until split-don't-lock (step 5).
`content/commit_policy.py` carries the in-book `/policy/commit` residue
(book-local yType), `assemble_batch_kuris` (granularity × longest-prefix
`path_overrides`), and the composition rule; `stack.set_commit_policy`
orchestrates residue → flush anchor → call-35 flip in that order. The per-commit
policy STAMP shipped as **YIP-0020** (commit 2.3.0, schema 4.5.0, re-mirrored):
`build_commit(policy=…)` + `content.commit_policy.policy_stamp` derive
`{granularity, checkpoint_n, write_model}` from the chain struct (+ the in-book
cadence where the key is at hand — `stack.commit`; the key-less anchor paths
stamp the chain wall with the per-update cadence they embody), attached before
signing; `commit:<kuri>` joined the admitted `summary.refs` vocabulary.
Remaining: checkpointing + index two-head (step 4), verify_book + fuzzer +
split-don't-lock (step 5), mnemchain/mummai (step 6).

### Rollout step 4 DONE — checkpoint anchoring + the index two-head model (this repo)

**The pending-head record** (`index/pending_head.py`, beside the outbox): one mutable,
committer-signed row per channel — pending head (commit/root/seq), anchored base, an anchor
submitted-but-unfinalized, and the window's trigger counters. `advance()` is a real CAS on the
stored pending head (sqlite UPDATE…WHERE / locked in-memory / Datastore parity) — the committer's
self-serialization; signing/verifying is canonical-JSON-minus-signature (`content/checkpoint.py`,
the commit-signing discipline).

**The pipeline** (`stack.py`): `commit()` routes through `_commit_checkpointed` when
`/policy/commit` opens a window (`commit_policy.checkpoint_windowed`) and a pending-head store is
wired — committer-SIGNED commit chained off the pending head, NO chain call, record CAS-advanced,
serving head recorded (lane 1). Guards up front: composition rule, signer == on-chain committer
(PR route named), must-sign (an unsigned pending chain is unrecoverable), riders refused.
`checkpoint_flush` = ONE `_chain_commit_root` per window (`from_root` = anchored base, `to_root` +
`commit_kuri` = pending head, `leaf_kuris` = the per-granularity window union incl. `path_overrides`
— `window_batch_kuris`); triggers: `every_n_commits` / `every_seconds` / `max_unanchored_bytes`
(`checkpoint_due`) + the >MaxArikurisPerCommit leaf-union overflow (ADDITIVE estimate — flushes
early, never late, never the legacy path) + policy-edit + explicit. Verify-after-write (incl. the
master gate) runs per pending commit AND per flush — the window is exactly what the chain can't
attest yet. `set_commit_policy` flushes an open window BEFORE the residue/flip (the boundary
anchor) and clears the record; a still-windowed book re-opens off the fresh chain state.

**Finality, not inclusion**: `client.channel_state_finalized` reads the channel's root + commit
head PINNED to the GRANDPA-finalized block; `confirm_checkpoint_finality` advances the local
anchored base (and the index's anchored head) only when the finalized view shows the submitted
root. Included-but-unfinalized stays `submitted_*`; an included-then-reorged anchor is re-driven by
the next flush (content-addressed ⇒ idempotent). Clients without the finality surface (fakes,
pre-`.[live]`) fall back to best-head reads flagged `finalized: False` — the pre-checkpointing
inclusion discipline, explicit.

**Crash recovery** (`stack.recover_checkpoint`): the chain gives the trusted base (finality-read),
the store gives the tail — `walk_pending_tail` from the record back to the base, every commit's
committer signature verified (`verify_pending_tail`; the record's own signature checked first;
`PendingChainBroken` on anything unverifiable). The committer restamps the record + heads and the
pipeline continues; the next flush anchors the recovered tail.

**The index two-head model** (`index/repository.py`, all three impls):
`serving_head`/`anchored_head` (+ the anchor's finalized block) per book, lane-1
`record_serving_head` on every pending commit, and the divergence quarantine
(`quarantine_pending_tail` — served-then-revoked commits filed for audit, idempotent). Lane 2
(`content.checkpoint.reconcile_anchor`, wired in `ops/watch-channels.py`, which already dispatches
per FINALIZED block): anchor on serving history → finality flip + the anchored-window store verify
(projection untouched — it keeps serving the pending tail); anchor ahead → verified catch-up (the
store-direct-writer fallback); divergence → chain wins unconditionally — wholesale rebuild at the
anchored root, tail quarantined, `divergence` alarm raised (operator-cleared, not healed by the
next refresh). **Alarms re-thresholded**: `serving > anchored` is healthy; `check_anchor_lag`
alarms only past the channel's on-chain `max_anchor_lag` behind finality, kind-scoped
(`clear_integrity_alarms(book, kind=…)`) so data-loss alarms are never collaterally cleared. Both
new kinds ride the existing `GET /integrity/status` surface.

Deliberately NOT in this step: `anchored:`-tagged / `?at=anchored` reads at the serving layer (the
two-head surface the server needs is in place; the read tagging goes with the serving work),
the committer-side reactive wake on a chain-side call-35 flip (safety already holds without it —
the flush re-reads chain policy per anchor, so a mid-window flip fail-fasts at dispatch with
nothing landed; the wake is a latency optimization for arann wiring), and verify_book +
split-don't-lock (step 5). Default remains `every_n_commits: 1` — nothing changes for any book
until its policy deliberately opens a window.

### Rollout step 5 DONE — verify_book + fuzzer extension + split-don't-lock (this repo)

Built out of order with step 4 (nothing in it depends on checkpointing machinery;
the checkpoint invariants are policy-driven checks over structures that already
exist — the book-side commit chain and the `/policy/commit` residue).

- **`content/verify_book.py`** — THE policy-aware verifier (§verification, first
  bullet, as specced): per-shape invariant dispatch, per-commit `policy`-stamp
  exemption (honored the moment the v2.2.0 stamp lands), `path_overrides`
  exemption when the caller holds the book key, pending-tail walk with
  ancestor-vs-divergence discrimination, committer-signature checks (injected
  sr25519 verifier), `max_anchor_lag` vs a caller-measured `anchor_lag_blocks`,
  snapshot mode (`at_head`) for archival media. Wired: `Stack.verify_book`
  (held-book pass), the chain-watcher's `_IndexRefresher` (a landed refresh
  verifies a bounded window; violations persist as `policy-*` integrity alarms
  on `GET /integrity/status` and block the alarm-clear path), and
  `verify_fixity(chain=, channel_id=)` (store fixity AND the policy verdict
  before `last_verified` is ever stamped; an older-anchor medium is a healthy
  snapshot iff its root is chain-attested). Watcher runs KEYLESS — a book using
  `path_overrides` on a batching tier over-reports there until the stamp YIP.
- **Fuzzer** (§verification, second bullet): the #204/#205 equivalence harness
  (`test_anchor_actions_delta.py`) now draws a random policy per case
  (granularity × write-model × chain shape), asserts IDENTICAL on-chain arikuri
  sets, and runs `verify_book` on both stacks; a second fuzz shrinks
  `MaxArikurisPerCommit` to drive the split tail. It caught two real defects on
  arrival: `anchor_book_delta` dropped the Detailed folder-yObj promise (fixed),
  and verify_book misread a stale local head as divergence (fixed).
- **Split-don't-lock** (§oversized, as specced): `Stack._split_commit_root` —
  k chained lock-free call-34 commits, intermediates holding the BASE root with
  honest slice-manifest commit yObjs (uuid-namespaced off the caller's commit so
  a crash re-drive rebuilds identical kuris), the LAST call advancing base→final
  with the caller's own commit. Replaces both the Content/Detailed hard raise
  and the AdHoc locked degradation; the lock is pre-v5-only now. An oversized
  FIRST anchor still raises (no base for the intermediates to hold — seed
  smaller / checkpoint early). Live-verify note for the acme smoke: the
  intermediates rely on the pallet accepting `from_kuri == to_kuri` (a no-op
  root move) on call 34.

Remaining: mnemchain/mummai (step 6).

## Open items

- ~~**Commit yType YIP**: the `summary` object + the `policy` stamp + `commit:<kuri>` in `refs`~~ —
  DONE: YIP-0019 (summary, 2.2.0) + YIP-0020 (stamp + commit: refs, 2.3.0), both re-mirrored.
- **`max_anchor_lag` units**: blocks (chain-native, watcher counts them free) vs seconds
  (human-native). Leaning blocks; decide at pallet authoring.
- **Divergence audit surface**: where the index quarantines a revoked pending tail and how long it
  keeps it (served-then-revoked reads may matter to someone).
- **frame-benchmarking** carried forward from v5 (call 35 is trivial; the batch call's real per-kuri
  weight still unmeasured).
