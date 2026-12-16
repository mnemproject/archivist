# Migration — operator `whoami`: `applications[]` → `projects[]` (whoami 2.0.0)

**One-time, per deployment. Idempotent. Self-applying via the request-loop preflight.**

## Why

The naming & taxonomy refactor renamed the operator's role-holdings on the `whoami` leaf from
`applications[]` to `projects[]`. The global schema followed: **`whoami` is now `2.0.0`** — `projects`
is *required*, `applications` is a deprecated optional kept only so old leaves still read
(yettagam YIP-0025). Deployments provisioned before this carry a `whoami` whose holdings live under
`applications[]`. The operator console (and any cross-archive reader) now reads `projects[]`, so until
the leaf is re-filed the operator's roles **don't show** — and a naive re-file would **orphan** them.

## The one rule

**Carry every holding over — do not re-file blank.** Each `applications[{app_id, roles}]` entry
becomes a `projects[{project_id, roles}]` entry with the **same id and the same roles** (this was a
field rename, not a re-id). Read the current leaf first; mirror it exactly.

## Detection (what the loop preflight checks)

The `whoami` leaf is filed **public** (`/whoami.yobj`, book-unsealed), so read it with no key. Migration
is needed iff the leaf still has a non-empty `applications[]` and no `projects[]`. If it already has
`projects[]`, this migration is done — skip (idempotent).

## Procedure

Everything the re-file needs is already **in the current leaf** (operator address, enc-key, book
coordinates, custodian + deployment fields, and the `applications[]` to migrate). The custodian runs it
— it is a **seed-signed chain write** to the operator's principal book.

1. **Read** the current `/whoami.yobj` (console, a `kilai` clone of the principal book, or the index).
   Record `operator_address`, `enc_public_hex`, `principal_book{uuid,channel}`,
   `custodian{address,request_book,request_channel,principal_book,index_url}`,
   `deployment{name,genesis,rpc,media,content_index}`, and **every `applications[]` entry**.

2. **Re-file**, mirroring the applications into `--project`:
   ```bash
   MNEM_OPERATOR_MNEMONIC='<custodian seed>' \
   MNEM_RPC='<deployment.rpc>' MNEM_KEYRING_PATH='<keyring>' MNEM_SHARED_INDEX_URL='<master index>' \
     ops/file-whoami.py \
       --book-uuid <principal_book.uuid> --channel <principal_book.channel> \
       --operator <operator_address> --enc-key <enc_public_hex> \
       --custodian <custodian.address> \
       --custodian-request-book <custodian.request_book> \
       --custodian-request-channel <custodian.request_channel> \
       --custodian-principal-book <custodian.principal_book> \
       --index <deployment.content_index> --media <deployment.media> --rpc <deployment.rpc> \
       --genesis <deployment.genesis> --name <deployment.name> \
       --project <app_id>:<role,role> [--project <app_id>:<role,role> ...]   # one PER applications[] entry
   ```
   The builder writes `projects[]` (whoami 2.0.0); the re-file **supersedes the leaf in place**
   (whoami is a singleton). The delivery must **project to the master index** (`MNEM_SHARED_INDEX_URL`
   / the loop's `index_pusher`) or a remote read resolves a stale root.

3. **Verify** — re-read `/whoami.yobj`: `projects[]` present with the same ids + roles; the console now
   shows the operator's projects.

## Safety

- **The seed never leaves the operator's machine** — env var / keyring only; never a bucket, repo,
  transcript, or command-line literal you keep. Pull it from the deployment's `custodian-key` secret,
  run, clear.
- **This is a chain write** (anchors to the principal book) — an explicit signing decision; review
  before confirming (never auto-sign — the operator/request-loop discipline).
- **`--project` must mirror the read `applications[]` exactly** — the anti-orphaning guarantee. The
  builder checks the role vocabulary, so a typo fails loudly rather than silently dropping a holding.
- Idempotent: re-running after success is a no-op-shaped re-file of the same `projects[]`.

## Provenance

Schema side: yettagam YIP-0022..0025 (schema 5.0.0; `whoami` 2.0.0). Builder: `content/whoami.py`
(writes `projects`). Consumer: the operator console reads `whoami.projects`/`project_roles`.
