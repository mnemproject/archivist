# 🗄️ family-archive — Operator Status

**🟡 needs attention** · `local` · chain **family-archive-chain** · refreshed 2026-06-26 18:40 UTC

## 👤 You

| | |
|---|---|
| **Address** | `5DhiQjDRRJzhdHafjtZTZe5ekTootupNqLYaGCbmDTRzVDsu` |
| Principal | family |
| Roles | scribe ✓ · custodian ✓ · actant on ch 1 |
| Balance | 100.000 MAI |
| Keys (custody, never the secret) | actant signer + content key — `deployments/family-archive/keys/` (mode 600) |

## ⛓️ Chain 🟢

| | |
|---|---|
| Name / id | family-archive-chain (`family-archive-chain`) |
| RPC | `ws://127.0.0.1:9944` — 🟢 reachable |
| Block | best **#142** · finalized **#140** (advancing ✓) |
| Sync | idle · 0 peers |
| Sudo | `5DhiQjDRRJzhdHafjtZTZe5ekTootupNqLYaGCbmDTRzVDsu` — **you** |
| Nodes | 1 · 🟢 local --dev (validator, ⚠️ ephemeral) |
| Identity | genesis `0x4e2b32…4df6` · spec_version 1 |

## 🧩 Services

| service | status | endpoint | notes |
|---|---|---|---|
| Chain node (RPC) | 🟢 up | 127.0.0.1:9944 | --dev |
| Index (lookup-path + outbox) | 🟢 up | 127.0.0.1:8800 | 0 pending writes |
| Media server | 🔴 down | 127.0.0.1:8066 | not started — Workflow 2 |
| Intelligence (doc analysis) | ⚪ not deployed | — |  |
| Data backup | ⚪ not deployed | — |  |

## 📚 Books

_Only the books you're related to (from the on-chain membership reverse-index) — not all channels._

| book | channel | your role | root_kuri | copies |
|---|---|---|---|---|
| inventory | 1 | actant | `blake3://a…f3a4` | 1 ⚠️ at risk |

**Totals:** 1 books · 1 channels · 3 arikuris · outbox 0 pending

## ⚠️ Attention

- **Media server down** — start it (Workflow 2) to serve content over `:8066`.
- **`inventory` has 1 copy** (at risk) — add a node / replica; 2 = good, 3 = best.
- **`--dev` chain is ephemeral** — it resets on restart. Migrate to a persistent chain when this archive is permanent.

---
_Refresh: `ops/operator-status.py …` (the archivist re-runs this after provision / book / grant / commit / node / drain). Generated 2026-06-26 18:40 UTC._
