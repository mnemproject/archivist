# <CHAIN-ID> — infrastructure inventory

> Canonical record of this chain's fleet, interfaces, and key custody. **Update and
> commit on every topology or key change.** If reality and this file disagree, reality
> wins — reconcile and commit. See also `ops/INFRA-PLAN.md`, `ops/RECOVERY.md`.

- **Chain id / name:** `<chain-id>`
- **Genesis hash:** `0x…`  ← immutable chain identity
- **Token:** <SYMBOL>, <N> decimals, ss58 <prefix>, genesis issuance <amount> to sudo
- **Metarium pallet generation:** v1(Topic) | v3(Channel)   ·   **pallet indices:** <…>
- **GCP project / zone:** `<project>` / `<zone>`   ·   **artifacts bucket:** `gs://<bucket>`
- **Last updated:** <YYYY-MM-DD> by <who>

## Nodes
| name | role | machine | disk | zone | internal IP | external IP | static-IP name | peer id | RPC | status | purpose |
|---|---|---|---|---|---|---|---|---|---|---|---|
| <name> | validator | e2-standard-4 | 100 GB | <zone> | 10.x.x.x | x.x.x.x | <chain>-<name>-ip | 12D3Koo… | localhost | RUNNING | bootnode + author |
| <name> | archive | e2-standard-4 | 500 GB | <zone> | … | … | … | (boot) | external | RUNNING | full history |
| <name> | full(public) | e2-standard-4 | 200 GB | <zone> | … | … | … | (boot) | public:443 | RUNNING | public RPC |
| <name> | build(ephemeral) | n2-standard-16 | 200 GB | <zone> | … | — | — | — | TERMINATED | build binary |

## Network & interfaces
| interface | endpoint | port | backing node | TLS | firewall tag | notes |
|---|---|---|---|---|---|---|
| public RPC | https://<host> , wss://<host> | 443 | <rpc-node> | LE (certbot) | mnem-public | nginx → 127.0.0.1:9944 |
| p2p | (per node external IP) | 30333 | all | — | mnem-node | bootnode multiaddrs below |
| prometheus | (localhost) | 9615 | all | — | — | not public |
| DNS | <host> A → <rpc-ip> | — | — | — | — | <provider> zone <id>, DNS-only |
| artifacts | gs://<bucket> | — | — | — | — | binary, chainspec, nodekeys/, blocks/ |

**Bootnode multiaddrs:** `/ip4/<v1-ip>/tcp/30333/p2p/<peerid1>`, `/ip4/<v2-ip>/tcp/30333/p2p/<peerid2>`

## Key custody & responsibilities
> NEVER store secret material here — only its location and custodian.

| key / secret | purpose | type | where stored | held by | rotation / recovery |
|---|---|---|---|---|---|
| sudo seed | root of chain (all privileged calls) | sr25519 phrase | <off-repo secrets file> + <vault?> | <person/role> | `sudo.setKey` |
| validator account seeds | AURA authoring | sr25519 | <secrets file> | <…> | re-key + setKeys |
| validator GRANDPA keys | finality | ed25519 (derived) | <secrets file> | <…> | rotateKeys |
| session keystores | what nodes author with | files on VM | `/var/lib/<svc>/chains/<id>/keystore` | node ops | re-insert |
| libp2p node keys | stable bootnode peer ids | files | `gs://<bucket>/nodekeys/` + local | node ops | regen → bootnodes change |
| GCP SA key | mnemctl + nodes touch compute/GCS | JSON | <off-repo path> | <…> | rotate in IAM |
| GitHub deploy key | pull private repo on build VM | ed25519 (read-only) | build VM | <…> | revoke in repo settings |
| DNS API token | public RPC A record | token | <secrets manager> | <…> | rotate at provider |
| TLS private key | https/wss | LE key | `/etc/letsencrypt` on rpc node | certbot | auto-renew |

## Genesis & recovery
- Genesis hash `0x…`; `genesis/chainspec-raw.json` (embeds wasm) + `genesis/<chain>-genesis.wasm` (sha256 `…`).
- Latest block dump: `gs://<bucket>/blocks/latest.bin` (last verified <date>).
- Recover: `ops/RECOVERY.md` (GitHub genesis + block dump → `import-blocks`).

## Changelog
- <YYYY-MM-DD> — initial fleet stood up (<N> validators, 1 archive, 1 public RPC).
- <YYYY-MM-DD> — <node added/destroyed/key rotated/sudo handover/runtime upgrade>, backup verified at <location>.
