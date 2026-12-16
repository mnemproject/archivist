# Chain registry — which chains does the user operate?

There can be **many** Metarium-forked chains (one chain today; others later). The
operator must never guess which one "the chain" refers to. The registry is the answer,
and it lives in **local memory** (the user's persistent memory dir), not in any repo —
because it spans repos and projects and must be recallable before any repo is open.

## How the registry works

One memory file per chain, `metadata.type: reference`, named `chain-<id>.md`
(e.g. `chain-<name>.md`), plus a one-line pointer in `MEMORY.md`. Each entry records
everything needed to *locate and talk to* the chain without rediscovery.

### Recall flow ("what chains do I have?" / any "the chain" reference)

1. Read the `MEMORY.md` index and any `chain-*.md` entries already loaded as context.
2. If exactly one chain → use it, state its name.
3. If several → list them (name + one-line role) and ask which.
4. If none recorded but the user clearly operates one → **discover and record it now**
   (see "Seeding an entry"), then proceed. A missing registry entry is a defect to fix,
   not a reason to stop.

### Entry schema (fill every field; "—" if genuinely n/a)

```markdown
---
name: chain-<id>
description: <id> — <one-line role>; RPC <host>; GCP <project>; repo <org/repo>
metadata:
  type: reference
---

# <Chain name> (<chain id>)

- **Relationship:** <why the user operates this — e.g. sudo owner / validator operator>
- **Genesis hash:** 0x… (the immutable chain identity)
- **Token:** <SYMBOL>, <decimals> decimals, ss58 <prefix>, genesis issuance <amount to sudo>
- **Source repo:** <org/repo> (branch) — local checkout at <path>
- **Runtime path in repo:** templates/solochain/runtime/src/…
- **Inventory:** <repo>/ops/inventory.md  ← canonical node + key record
- **GCP:** project `<project>`, region/zone `<…>`, artifacts bucket `gs://<…>`
- **Public RPC:** https://<host> / wss://<host>  (fronted by nginx on the full node)
- **DNS/TLS:** <provider> zone <…>, A record <host> → <ip>, cert via certbot
- **Secrets location (OFF repo, OFF GCS):** <path to keys file>; GCP SA key at <path>
- **Deploy mode:** remote | local | hybrid
- **Key custody summary:** sudo seed held by <who/where>; see inventory.md for full table
- **Notes / discrepancies:** <e.g. org rename pending, pallet version, etc.>

Related: [[metarium-ecosystem-repos]] [[serving-url-standard]]
```

## Seeding an entry from a live chain

If a chain is live but unrecorded, discover the facts (don't invent them) and write the
entry:

- **Genesis hash + token:** from the repo's `genesis/GENESIS.md` / `genesis/chainspec-raw.json`
  `properties`, or query `chain_getBlockHash(0)` and `system_properties` on the RPC.
- **Nodes / project / bucket:** from the repo's `ops/DEPLOYMENT.md` / `ops/README.md`,
  cross-checked against `gcloud compute instances list`.
- **Public RPC host:** the repo docs; verify the live TLS cert subject with
  `echo | openssl s_client -connect <ip>:443 -servername <host> 2>/dev/null | openssl x509 -noout -subject`
  — the cert CN is the *actual* working hostname (repo docs can be stale).
- **Secrets location:** note the *path*, never the contents.

After writing `chain-<id>.md`, add the pointer line to `MEMORY.md`.

## Where the real entries live (NOT in this sharable skill)

This skill is **shared with others, so it carries no specific chain's values** — no real RPC hosts, IPs,
project names, genesis hashes, or key paths. Each chain *you* operate is recorded **privately**, in two
places, and you seed/refresh them from the live chain (see "Seeding an entry" above), never from this doc:

- its **registry entry in your local memory** — `chain-<id>.md` (+ the `MEMORY.md` pointer);
- its full node/key/infra record in that chain's **`<repo>/ops/inventory.md`** (the source of truth).

## Keeping it honest

The registry is a cache of pointers, not the source of truth — the repo's `inventory.md`
and the live chain are. When they disagree, the live chain wins; fix the registry and the
inventory. Re-verify the public RPC host and node IPs whenever a status check surprises
you (DNS moved, IP changed, cert renewed).
