---
name: chain-<id>
description: <id> — <one-line role>; RPC <host>; GCP <project>; repo <org/repo>
metadata:
  type: reference
---

# <Chain name> (<chain id>)

- **Relationship:** <why the user operates this — sudo owner / validator operator / dev>
- **Genesis hash:** 0x…
- **Token:** <SYMBOL>, <N> decimals, ss58 <prefix>, genesis issuance <amount> to sudo
- **Source repo:** <org/repo> (<branch>) — local checkout at <path>
- **Metarium pallet generation:** v1(Topic) | v3(Channel)
- **Inventory (canonical):** <repo>/ops/inventory.md
- **GCP:** project `<project>`, zone `<zone>`, artifacts bucket `gs://<bucket>`
- **Public RPC:** https://<host> / wss://<host>
- **DNS/TLS:** <provider> zone <id>, A <host> → <ip>, certbot
- **Secrets (OFF repo, OFF GCS):** <keys file path>; GCP SA key <path>
- **Deploy mode:** remote | local | hybrid
- **Key custody summary:** sudo seed at <where>, held by <who>; full table in inventory.md
- **Notes / discrepancies:** <…>

Related: [[metarium-ecosystem-repos]] [[chain-<other>]]
