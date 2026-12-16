# Endpoint cutover runbook — moving a deployment's index/media domains

Changing which index/media a channel talks to is a **staged, chain-authoritative** migration, not a flip.
The chain-published `channel_config` binding is the source of truth clients resolve; the index answers `421`
for a channel published elsewhere and clients (`endpoint_resolver`, `HttpGatewayBackend`) re-resolve and
follow it. So a cutover is: publish the new binding, propagate what operators cache (their whoami), verify
everyone re-resolves, keep the old domains answering `421` through a grace window, then retire. Do it in
order — each step's WHY is why it can't be skipped.

**The one rule that overrides everything:** never retire the RPC *and* all old content endpoints in the same
window. The chain is the recovery root — if a client's cached endpoints are all dead AND it can't reach a
live RPC to re-resolve the new binding, it is stranded. Keep the RPC stable across any content-endpoint
cutover.

## 0. Preconditions

- **`ops/verify-backup.py` is green.** A cutover mints/rewrites nothing catastrophic, but it is a
  disruptive change — do not begin one on top of an unbacked custody state. A key that isn't in a verified
  backup doesn't exist.
- **`ops/propagate-custodian-config.py` runs clean** on the current config (no pending diffs) — you want a
  known-good baseline before you change the binding, so the only diff after step 1–2 is the cutover itself.
- **The member registry matches the chain snapshot.** `propagate-custodian-config.py` enumerates operators
  from `members/active/` and cross-checks `principal_channels_snapshot()`; an empty diff there proves the
  operator set you're about to re-point is exhaustive (run `ops/backfill-operator-seats.py --from-chain`
  first if it isn't).

## 1. Publish the new binding

For each channel being moved, update its `channel_config` (`index_endpoint` and/or `media_endpoint`) and
re-publish it to the channel's `functional_metadata`. WHY: the published `channel_config` is what
`endpoint_resolver.resolve(book)` reads — until it points at the new endpoints, no client reroutes.

There is no dedicated ops CLI for this yet; it is a code API on the inventory stack:

```python
# per channel being moved — file the new source-of-truth record, then publish it to the channel
cfg = physical.channel_config.build_channel_config(
        target_book=<book_uuid>, channel=<channel_id>,
        index_endpoint="https://new-index.example", media_endpoint="https://new-media.example")
inv.file_channel_config(cfg, signer=custodian, committed_at=now)          # source of truth (custodian book)
physical.channel_config.publish_channel_config(mnembook, channel_store, <channel_id>, cfg, signer=custodian)
```

`publish_channel_config` is content-first (store the public config → `add_arikuri` → `set_functional_metadata`)
and idempotent. An unset field inherits the deployment core endpoints (step 2), so you only name what moves.

## 2. Update `deployment_config` in the custodian book

Set `core_index_endpoint` / `core_media_endpoint` to the new domains (and prepend the new RPC to `rpcs`,
PRIMARY FIRST, keeping the old as a backup entry). WHY: unset per-channel `channel_config` fields fall back
to these deployment core endpoints, and the `rpcs` list is the backup-RPC set propagated into every whoami.

The record is a singleton: a re-file REPLACES it whole, so every field you are not changing must be carried
from the current record, or the re-file erases it. That includes `chain_name` and `code` (where this chain's
code channels are; dropping it strands every installer's coordinates on the next propagate).

```python
from physical.deployment_config import build_deployment_config, code_block
cur = inv.read_deployment_config()
cfg = build_deployment_config(
        genesis=<genesis>, rpcs=["wss://rpc.example", "wss://old-rpc.example"],
        core_media_endpoint="https://new-media.example", core_index_endpoint="https://new-index.example",
        chain_name=cur.get("chain_name"), code=code_block(cur))
inv.file_deployment_config(cfg, signer=custodian, committed_at=now)
```

## 3. Propagate to every operator whoami

```
ops/propagate-custodian-config.py            # dry-run first: inspect the per-operator diff
ops/propagate-custodian-config.py --apply     # re-project custodian.* / deployment.* into each whoami
```

WHY: an operator's whoami is the durable copy of your endpoints they read when their cache is cold. A
custodian-field change is **not done** until this re-projects it into every operator's whoami. Verify the
counts: `updated == active operators` (operators with no principal/enc-key are skip-reported, never
half-written).

## 4. Verify re-resolution per operator

For at least one book per moved channel, confirm the whole path reroutes:

1. **`root_kuri` probe against the NEW index** — the new index serves the book (200, correct root).
2. **`read-correspondence` against the new endpoints** — an operator round-trips a real read through the
   new index + media.
3. **The OLD index answers `421` pointing at the new** — hit the old index for a moved book and confirm it
   returns `421` with the new `index_endpoint`/`media_endpoint` in the body. This is what lets a client that
   is still cached on the old domain self-correct.

## 5. Grace window — old domains keep serving `421`

Leave the old index/media domains up, answering `421` (with the new-endpoint hint), for **at least the
longest operator poll interval × a safety factor** — suggest **7 days**. WHY: a resolver caches a binding
for its TTL and only re-resolves on expiry or on a `421`; a client that polls slowly must get a live `421`
(not a dead host) to learn the new endpoints. Monitor the `421` rate on the old domains — it should fall to
zero as clients migrate. Retiring before it does strands the slow pollers.

## 6. Retire the old domains

Once the `421` rate on the old content domains has decayed to ~zero across a full poll cycle, retire them.

**RULE (in bold, because it is the recovery invariant): never retire the RPC and all old content endpoints
in the same window.** Keep the RPC stable across any content-endpoint cutover — the chain is the recovery
root a stranded client falls back to. Move content endpoints first; move the RPC, if ever, in a separate,
later window with its own grace period, and only while the content endpoints are stable.

### Rollback

If step 4 verification fails or `421` rates misbehave: **re-publish the OLD binding** (step 1 with the old
endpoints) and re-run `ops/propagate-custodian-config.py --apply`. Whoamis re-propagate to the old
endpoints and clients re-resolve to them on their next `421`/TTL. Because the old domains were never
retired (step 6 hasn't happened), rollback is a re-publish + re-propagate — no data move, no downtime.
