# Scaling a mnem application — the principles, and the measured limits behind them

> Reference for anyone designing a mnem app that must carry more data or more writers. Every number here
> came from running code; where something is unmeasured or extrapolated it says so. Measurements are against
> `origin/main` `1f356634`; re-run `bench/treebook-scale/` before trusting them against later code.

## The principle

**Scale OUT, not UP, and shard on a prefix of one stable identifier.** At every layer the answer is more
independent domains — more books, more channels, more chains — never a bigger single one. And the shard key
is the same identifier throughout (for a member-facing app, the member uuid), applied at different
granularities. One shard function, many uses.

The corollary is the rule that saves the most pain: **a prefix, never a modulo.** With prefix routing,
doubling the shard count moves exactly the members whose next bit flips — half, mechanically, with paths
unchanged. With `id % K`, changing K reshuffles nearly everyone. This costs nothing to adopt on day one and
cannot be retrofitted cheaply.

## The layers, and what actually binds at each

Work down this list when something is too slow. The wall is rarely where people look first.

| layer | how it scales | measured limit |
|---|---|---|
| **content bytes** | content-addressed; namespaced PER BOOK by default, with `put(shared=True)` writing to the deployment-wide namespace | effectively unbounded. Dedup is three-part: FREE within a book (`put` is idempotent by kuri, and the cascade relies on it for every unchanged folder); NOT across books by default; across books only for shared/public bytes |
| **the tree** | by path DEPTH, not by count | **per-update cost is FLAT in member count** — 5 PUTs / 5 GETs at 1k, 100k *and* 1M |
| **the commit session** | K books = K committers | ~900 posters/window local; **~60–240 cloud (extrapolated)** |
| **the chain (channel)** | K channels, then K chains | 2,046 arikuris/commit → **~640 posters** at `detailed` granularity |
| **the index** | redirects instead of copies; store `book_uuid` so cross-book queries can filter (ADDITIVE — do NOT remove the ancestor, see below) | write VOLUME (below), NOT entity-group contention — verified on example-tenant-project: Firestore in DATASTORE_MODE |
| **reads** | CDN for bytes, index query for listings | bytes unbounded; listings are a query-planning problem |

**The tree is not the wall.** That is the single most useful measured fact: a member who never posts costs
nothing, so stored population and write throughput are independent axes. "Millions of users" and "thousands
posting at once" are different problems, and the first is already solved by content addressing plus a
sharded path.

## The chain axis

A chain is a CAS domain and a block-production domain. Books scale to channels; channels scale to chains.

**Cross-chain addressing already exists and needs no new naming.** `bookUUID = uuid5(genesis-hash :
channel_id)` — the genesis hash IS the chain identity — and `mnem://<chain>/<bookUUID>/…` is the portable
chain-qualified address (derivation in `content/book_id.py:22-27`; the URI form in `content/qr.py`). A second chain is therefore additive: new genesis, new channels,
new books, same derivation, same URIs.

What a second chain costs: no cross-chain atomicity whatsoever (there is none across channels either), a
watcher subscription per chain, and validators/infrastructure per chain. What it buys: independent block
production, so it is the only axis that relieves per-block extrinsic capacity.

**Per-block extrinsic capacity is NOT determinable from this repo** — the runtime lives in
`MetariumProject/Metarium`. Measure it on a live chain before sizing anything against it.

## Decide now, or defer — the asymmetry rule

Decide early ONLY what is expensive to retrofit. Everything else is a lever to pull when measurements
demand it.

**Decide now (cheap today, a full re-layout later):**
- **Path shard depth.** The path IS the layout; changing it rewrites every path. Depth 2 (`<ab>/<cd>`,
  65,536 buckets) is correct to ~65M members at ~1000 entries/folder, and costs one fewer folder rewrite per
  update than depth 3.
- **Prefix routing, not modulo** — see above.
- **No hardcoded book/channel/chain.** Resolve through one function (`book_for(id)`) that returns the single
  book today. This is a stub now and it is what turns a future split into a config change instead of a code
  sweep. The expensive places are where an identifier gets BAKED IN: a stored record, an index key, a URL.
- **No unbounded cross-member folder**, and no non-shard siblings under a sharded root.

**Defer (free to add later):**
- K itself. K is a routing layer above the path; the path inside a book does not depend on it.
- Committer count, signer count, window length, chain count.
- Ranking, weights, and any projection field — a query surface is not a layout.

## Shard boundaries are consistency boundaries

**No invariant may span a shard.** Uniqueness, counters, and exact "top N at an instant" cannot cross books,
channels or chains. Keep the registry that enforces uniqueness UNSHARDED — if username claims were sharded,
two members could claim one name in different books and both succeed.

Order across shards by a value carried IN the record, never by anchor order — anchor order is an artifact of
which shard you landed in. The ordering key must be SERVER-assigned or a client can backdate itself to the
top, and it is approximate under clock skew across instances: fine for a feed, not a total order.

## Composition belongs in the projection

Do not build a composite tree on chain. A mount that grafts one book into another needs a second write,
ordered after the first, whose failure leaves content existing and unreachable.

Instead: **the index composes.** A mount path is a REDIRECT to other coordinates, resolved at projection
time. Two properties make this work:
- **Redirect by (channel, path), never by kuri.** Coordinates are stable, so a source update requires no
  touch of the redirect — the watcher re-projects the source and every redirect into it stays valid. A
  kuri-valued redirect turns each source update into a fan-out of rewrites.
- **Anchor the RULE, not each application of it.** The composition rule is one small record that changes
  rarely; anchor that. Applying it across millions of records then costs nothing on chain, and the index
  stays rebuildable because a rebuild reads the rule from a book rather than from config.

What you give up is attestation of the composition: individual records stay verifiable, "this was in the
feed" becomes something the index asserts. Decide that deliberately.

And re-apply the SOURCE's visibility at projection. A mount rule must never become a privilege escalation.

## Derived surfaces must be rebuildable

A projection is a cache. If it cannot be rebuilt from the anchored roots, it has silently become the source
of truth — and it is then load-bearing without any of the chain's guarantees. Test the rebuild; do not
assume it. Durability and discoverability are different failure domains, and only one of them is protected
by the chain.

## Measure before you shard

Sharding the wrong layer costs real money and solves nothing. Two worked examples from the same codebase:

- **A single-line hot spot beat the architecture.** `validate_yobj(strict=True)` re-validated the SCHEMA
  against the meta-schema on every folder yObj — 4.65 ms each, ~40× available from caching the compiled
  validator. **Be precise about the share: 96.5% is of `build_list_yobj`'s time on SMALL folders, not of
  all cascade CPU.** Against a real window it is ~77% (13.33 s shipped vs 3.00 s cached at N=1000) and
  only ~17% on a 1000-entry folder, where hashing and serialization dominate. The win is real; the
  original attribution was not.
- **The ceiling was somewhere else entirely.** The chain's 2,046-arikuri commit cap binds at ~640 posters,
  BELOW the cascade limit — so adding books would not have helped. Check granularity settings before
  buying infrastructure.

**And one trap — MODELLED, not measured: K books with ONE committer is far worse than K=1** (51.9 s at
K=8 vs 12.2 s). Those figures are arithmetic — `k × mean_per_book_wall + k × anchor_secs` over FOUR sampled
books with an ASSUMED 6.0 s anchor, so at K=8 the assumed anchors are 48 of the 51.9 s. The direction is
sound — the K anchors serialise, so one committer gains nothing from more books — and the magnitude is a
model. K only pays with ~K parallel committers — and K committers sharing one
signer get NO parallelism, because submits from one signer are nonce-serialized. Every increment of K also
costs a signer. The benefit converges on the anchor floor from K≈8, so K is never large.

## The checklist

1. What is actually slow? Measure. Do not shard on a hunch.
2. Is it a hot spot rather than a limit? Fix that first — it is usually a bigger multiplier.
3. Is it a settings ceiling (commit granularity, window length) rather than a structural one?
4. Only then shard — outward, on a prefix, at the layer that actually binds.
5. Does any invariant cross the new boundary? If so it stays unsharded.
6. Can the derived surfaces still be rebuilt? Prove it.

## The index projection is O(M) today, not O(N) — measured 2026-08-18

The tree scales. **The projection behind it does not**, on several live paths, and this is the first thing
to fix before any sharding. A delta touching N paths in a book of M total paths costs O(M) index writes
wherever a `TreeBook` is repository-wired, because `TreeBook._write_through` calls `put_book` — a wholesale
DELETE-then-re-INSERT of every path — and `_recascade` calls it on EVERY write verb (`treebook.py:147`,
`:573`; the Stack wires the repository at `stack.py:150-151`).

Live O(M) paths, all per-commit or per-window:

- **every pending write in a checkpoint window** (`stack.py:1714`) — routed BEFORE the delta fast path;
- **every sync commit that misses the delta gate** (`stack.py:1153`, gate at `:1126-1129` — any book with a
  commit policy, a wired pusher, or riders);
- **`anchor_actions` fallback — twice per rebase attempt, up to 5 attempts, so up to 10 × O(M) for one
  window** (`stack.py:2133` + `action_log.py:392`), on any book that is not `_delta_safe` — a cached-False
  property, so permanent for that book in that process;
- **the App Engine cascade adopt** (`projection_cascade.py:203-208`), which catches bare `Exception`, so a
  transient GCS timeout, 403 or TLS error escalates a ONE-LEAF delta into `remove_book` + full re-insert.

O(N) holds only via `anchor_actions_delta` (`stack.py:2301-2370`) and the warm branch of `refresh_tree`.

**Cost per path written:** the entity carries 6 properties, none excluded from indexing, plus 3 composite
indexes — roughly **16 index writes per path**. A wholesale rebuild of M paths is ~2M entity mutations
≈ **32M index writes**, unbatched, all under one book ancestor. `delete_where` is an
unchunked `delete_multi`, so a large book may hit Datastore's per-commit mutation cap as a hard failure
rather than merely being slow.

**A correction, because this doc previously implied otherwise.** `example-tenant-project` runs **Firestore in
Datastore mode** (`gcloud firestore databases list --project=example-tenant-project` → `DATASTORE_MODE`, `PESSIMISTIC`), not legacy Cloud
Datastore. So the ~1-write-per-second-per-entity-group throughput limit **does not apply**, and non-ancestor
queries are **strongly consistent**. Note the asymmetry: strong consistency is what the ancestor
BOUGHT; the per-group write limit was a COST it imposed. Datastore mode removes the cost and grants the
benefit anyway. What remains
expensive is the sheer write VOLUME of a wholesale rebuild (2M mutations, ~32M index writes, unchunked),
which is a real problem regardless of grouping. Fix the wholesale; do not shard to escape a contention
ceiling that project does not have.

**But the ancestor is NOT mostly cost.** It also carries KEY UNIQUENESS, and dropping it naively
**silently corrupts the entire index — and because the collision is STRUCTURAL, no re-projection repairs it
while the code is wrong**: re-project book B and book A clobbers it again on its next rebuild. (By this
doc's own rule that a projection is a cache, no ARCHIVE data is lost; the chain and the store are
untouched. That is the precise claim, and it is worse than it sounds, because a cache you cannot rebuild
has stopped being a cache.) `_key` (`datastore_repository.py:422-423`) builds `(ArchivistBook, book_uuid, ArchivistPath,
<path>)` and the entity NAME is the bare path string — so without the ancestor every book's
`/manifest.yobj` is the SAME key and books overwrite each other, while `delete_where(..., ancestor=anc)`
inside `put_book` (`:124`) becomes a whole-kind wipe that deletes every book's paths on one book's rebuild.
`index.yaml`'s own comment says its composites are `(ancestor, parent, path)` deliberately.

**And the benefit usually claimed for it is not a benefit of it.** Cross-book queries are ALREADY
expressible: an ancestor is a KEY PREFIX, not a query restriction, and `_query`
(`datastore_repository.py:425-426`) passes `ancestor=None` when none is given. What blocks a cross-book
query is one missing property — path rows deliberately do not carry the book (`:129`: "The book_uuid is NOT
stored — the ancestor key carries it"). **Storing `book_uuid` as an indexed property is ADDITIVE**: keys,
`delete_where` and all three composites unchanged, no re-projection, no data-loss surface.

So dropping the ancestor buys **uniformity, not capability** — and the price of that uniformity is a
**full re-key**, not one property: the entity name must
itself carry the book (`<book_uuid>/<path>`), `delete_where` must filter on an indexed `book_uuid` AND be
chunked (Datastore mode still caps mutations per commit, so an unchunked `delete_multi` is a hard failure),
all three composites must be redefined and DEPLOYED BEFORE the querying code, every `ancestor=` call site
changes, and existing entities keep their old keys — so the cutover is a full re-projection, safe only
because the index is derived from anchored roots.

**The recipe above is known-good, not theoretical** — it was implemented correctly once during this work
(entity name carrying the book, `delete_where` filtering on `book_uuid`) and reverted only because finding 2
removed the reason to do it at all. This section is a price, not a prohibition.

**A NEW ancestor-less kind is cheap; converting the EXISTING one is not** — you choose a new kind's key
shape, whereas `ArchivistPath`'s key already assumes the ancestor. But note what that asymmetry is FOR: on a
Datastore-mode deployment an ancestor-less new kind buys nothing functional — it relocates the book
identifier from key prefix to key name, and must still supply uniqueness and scoping itself. **The
asymmetry only bites if you were going to convert `ArchivistPath`.**

**There is no guard anywhere** — no retry, no backoff, no circuit breaker, no size threshold that refuses a
wholesale rebuild. The only signal is a diagnostic `stats["path"] == "wholesale"` string in a log line.
The escalation is also STICKY: a pruned or corrupt blob in the base tree makes the delta path raise every
window, and `_wholesale` then SUCCEEDS (it only needs the target tree), so it raises no integrity alarm.

The repo's own `docs/session-commit-efficiency-audit.md:134` already names the fix — switch `_write_through`
to `index_refresh.refresh_tree` — and it is still open.

**The principle this illustrates: a flat-cost core does not give you a flat-cost system.** Measure the
projection, not just the tree. The cheapest surface to overlook is the one that is merely derived.
