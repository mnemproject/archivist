---
name: mnem-archivist-file
expose: operator
description: >-
  File, retrieve, and browse content in a mnem ARCHIVIST deployment — the
  day-to-day archiving actant. Use this WHENEVER the user wants to: archive /
  file a document (or bytes) into a mnembook, retrieve content back by path,
  list a folder, get a stable shareable permalink or QR for a path, or make a
  commit. It operates over a deployment that the **mnem-archivist-operator**
  master skill already provisioned (chain + content store + index + media
  server); if there is no deployment, defer to that master skill to stand one
  up first. This is the content SUB-SKILL — it does NOT provision, operate, or
  tear down infrastructure (that's the master skill), and it delegates the chain
  to the metarium skills.
---

# mnem archivist — file / retrieve

> **Status (2026-06-26): BUILT + live-validated.** File/retrieve/list/commit run end-to-end across the real
> chain + index + media server (`ops/live-e2e-eval.py`, on a live Metarium solochain). The model is in the operator
> skill + `docs/architecture.md`; this sub-skill is the day-to-day actant over a provisioned deployment.

The **archiving actant**: the skill you invoke to actually *put a document into the archive and get it
back*. It assumes a running deployment (the `mnem-archivist-operator` master skill stood it up and holds
the registry of books + keys). Each write is a **commit** — the content is sealed, content-addressed,
filed into the book's tree, and the new whole-book `root_kuri` is anchored — so filing is versioned +
auditable, not a blind upload.

> **Talk in BOOKS, not channels.** A `mnembook` / **book** is the user-facing unit (a content book, the
> inventory book). **`channel` is the on-chain implementation name — never say it to the operator** ("create
> a new book", not "a new channel"; "your books", not "channel 2"). The code still uses `channel_id`
> internally; this is about how you SPEAK. Content ingested from a disk is a **new content book**, separate
> from the inventory book.

## Before you act — preconditions

1. **A named deployment must exist.** The operator may run several archiving systems, each named — recall
   the target one from the deployment registry (the master skill's memory): its mode (local/cloud), the
   `Stack`, which chain it uses, the book↔channel binding, the content key, and the signer's actant
   rights. If the user didn't say which, ask; **if none exists → STOP and invoke the master skill
   `mnem-archivist-operator`** — it owns setup and offers ALL the ways to start: create **LOCAL**, create
   **REMOTE (cloud)**, or **JOIN** an existing deployment. Do NOT present your own create/join options or
   improvise provisioning here — this sub-skill only files into an *already-provisioned* deployment.
2. **Write needs actant rights; read needs listener rights** on the book's channel. If the signer/reader
   lacks them, that's an ACL grant — a master-skill *operate* action (`add_actant` / `add_listener`),
   not this skill's job. Ask for it; don't try to self-grant.
3. **Sealed bytes.** You file plaintext + the content key; the store holds ciphertext. Never log the key.

## Routing — pick the action

| The user wants… | Workflow |
|---|---|
| "archive / file this document at <path>" | **File** |
| "save this link / download this and keep it for reference" — path NOT yet chosen, material is someone else's | hand off to **mnem-archivist** (the INTAKE judgement: licence FIRST — recorded at intake, *enforced at publication* — base folder + tier + shard, the sharding validation, the `archive_process_report`); it comes back here — or to mnem-kilai — with a settled path, a tier, and possibly a `non_distributable: true` marker that every retrieve / permalink / serve path must be built to honour |
| "get / open / download <path>" | **Retrieve** |
| "what's in <folder>", browse | **List** |
| "give me a link / QR for <path>" | **Permalink / QR** |
| "post to my timeline", start a timeline, read my timeline | hand off to **mnem-kodi** (the Timeline APP skill — multi-instance create, post, read, switch-format, drain) |
| file from a device / as a member with no infra (over HTTP) | **Remote write** (below) |
| file a governance ask (create_book / grant_balance) to a custodian | **Remote write** — `ops/file-request.py` |
| an OPERATOR on their own machine saves files / a folder into a book they hold a seat on (a joined identity in the operator vault, no node) — this row wins over "member with no infra" whenever the person has a vault identity | **Through the Reading Room** (below), never a hand-built stack |
| link what was filed: labels, edges, the people / places / things / events it shows | **mnem-graph-review** (required on every filing, between stage and push) |
| grant someone read/write, provision, tear down | hand off to **mnem-archivist-operator** |

## An operator's files go through the Reading Room

**Read this before reaching for `stack.commit`, `build_stacks`, `origin_stack.commit` or kilai.** Those are the
deployment's own tools: a creds-holder running the Stack, or a code book's git-shaped worktree. An **operator on
their own machine** has a joined identity in the operator vault and a seat on a project's books, and runs no node.
They file **content** through the Reading Room (the `mnem-reading-room` repo, its `reading-room` skill):

```bash
# from the mnem-reading-room repo root (save-folder.py lives there, not in this repo)
.venv/bin/python ops/save-folder.py <folder> --archive <a> --book <uuid> --to /<folder-in-book> --stage-only
#   REQUIRED: the graph review round on the staged batch (mnem-graph-review), then
#   show the person every row, the edges and the coverage line; on their word:
.venv/bin/python ops/save-folder.py <folder> --archive <a> --book <uuid> --push -m "<their message>"
```

What the room does that a hand-built write gets wrong:

- **A leaf is a record, not the file.** `scores.json` becomes the record `/<folder>/scores.json.yobj`, a
  schema-complete yObj (`ytype`, `source` naming the sealed bytes by address, probed metadata). Raw bytes written
  at a `.yobj` path are NOT a record, even when they happen to parse as JSON: nothing names them as a document's
  content, and no `ytype` or `source` describes them. Check a leaf for `ytype` and `source`, not for parseable
  JSON. Writing to the unsuffixed path (`/<folder>/scores.json`) makes a second, duplicate leaf instead of
  updating the record.
- **One commit for the whole folder.** Stage N files, then push once: one signed commit, and the root moves once.
  That is the bulk path for a node-less actant. `stack.commit` per file would anchor N times, and `commit_batch`
  needs an outbox the remote-actant stack does not have. The room pushes over the deployment's public RPC by default
  when it names one, else over the relay; no VPC access and no node of your own are needed.
- **The batch is graph-reviewed before it is pushed** (required: **mnem-graph-review**). Between `--stage-only`
  and `--push`, every item gets a real label and description, edges inside the batch, and edges to the people,
  places, things and events it shows (entity records in the archive's `/entities` namespace, linked by
  `metarium://` URI). Re-staging a record keeps its path, so `--push` still matches what `--stage-only` showed.
- **The batch is reviewed.** `--push` sends exactly what `--stage-only` showed (`expect_paths`). A mistake is fixed
  by the next batch: the room's `…/delete` stages the removal of a leaf, and re-uploading the file at its own name
  replaces the record. Both are ordinary, reviewed commits.

Reading back is the room too: `GET …/books/<book>/list?folder=…`, `…/record?path=/x.yobj` (the record) and
`/media/<a>/<book>?path=/x.yobj` (the bytes it names).

**Seats are per book.** A role like `data-editor` on a project grants write on its DATA book, not its code book.
`GET …/holdings` shows what is held. Ask for more with a `grant_write` request through the room, on the person's
word (a request is signed with their key), before planning a push. A hand-over to another machine should name the room and these commands, so the next agent does not have to
rediscover them.

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous,
or when the user asks what's happening; mark the active workflow with `▶`.

```
              ┌──────────────────────────────────┐
              │ Preconditions                    │  which deployment? which book?
              │ no deployment → hand off to      │  actant/listener rights? key?
              │ mnem-archivist-operator          │
              └────────────────┬─────────────────┘
        write                  │                  read
   ┌───────────────────────────┼──────────────────────────────────┐
   ▼                           ▼                                  ▼
┌────────────────────┐  ┌──────────────┐  ┌────────────────────────────┐
│ File (a commit)    │  │ List         │  │ Retrieve                   │
│ seal → file leaf → │  │ folder       │  │ path → kuri → unseal, or   │
│ commit yObj →      │  │ children     │  │ :8066 permalink (listener  │
│ anchor root_kuri   │  └──────────────┘  │ gate; SourceOffline ≠ 404) │
└─────────┬──────────┘                    └─────────────┬──────────────┘
          │ sync: approve + anchor now                  ▼
          │ lazy: outbox → drain (operator)   ┌──────────────────┐
          ▼                                   │ Permalink / QR   │
   report root_kuri + commit_kuri             └──────────────────┘
  ACL grants · provisioning · drain → mnem-archivist-operator · chain → metarium-*
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter,
re-render the whole block at each milestone, stable step numbers — see `skills/README.md`).
Example, mid-file:

```
File "letters/1994-06-12.pdf" → book "family-archive" · sync   [3/5]
  ✅ 1  deployment + book resolved, actant rights confirmed
  ✅ 2  bytes sealed + content-addressed (leaf kuri)
  ▶️ 3  tree re-cascaded — new root_kuri deriving…
  ⬜ 4  commit yObj recorded (chained to previous)
  ⬜ 5  anchor approved by operator + confirmed on-chain
```

## File a document (a commit)

**Before the commit, run the graph review round (required: mnem-graph-review).** Compose the record's
`label`, `description` and `graph[]` from what the item shows, not from its filename, and commit any new entity
record to the archive's entities volume FIRST, so no edge points at a record that is not there. A commit with
no edges asks the person a second time.

```python
leaf_kuri, root_kuri, commit_kuri = stack.commit(
    book_uuid, path, data, channel_id,
    key=content_key, signer=actant, committed_at="<iso-8601>",
    summary={"title": "<one-line subject>",                   # the committer WRITES this (YIP-0019):
             "body": "<why, optionally>",                     # a git-style message object on the commit
             "refs": ["request:<uuid>",                       # cite the request-book ask it fulfils
                      "commit:<kuri>"]},                      # a commit in ANOTHER book this one
                                                              #   happens-after (YIP-0020, optional)
    async_chain=False)   # a bare string works too (becomes {"title": …}); see "sync vs lazy" below
```

This seals → content-addresses → files the leaf → re-cascades the tree to a new `root_kuri` → records
a commit yObj (the changelog, chained to the previous) → anchors `root_kuri` as the channel's custodian
metadata — under the commit-thread lock on an ad-hoc channel (the default), or as ONE lock-free
extrinsic on a commit+root-only channel (`adhoc_arikuri_allowed=false`, metarium v5: the pallet
writes commit+root arikuris itself atomically with the CAS; leaves are not individually attested).
The stack branches on the channel's on-chain policy automatically — and STAMPS that policy on the
commit yObj (`policy: {granularity, checkpoint_n, write_model}`, yType 2.3.0 / YIP-0020; automatic,
no caller action) so history carries its own rules. Re-filing the same path makes a new version (the commit's
`change` is `modified`). Report the path, the new `root_kuri`, and the `commit_kuri`. (A commit moves the
chain + the book's root, so if the operator keeps an `OPERATOR_STATUS.md` panel, refresh it
— `ops/operator-status.py … --out …` — to reflect the new block / root / copy count.)

> **Anchoring SIGNS an extrinsic with the operator's actant key — that's an explicit decision, never
> auto-sign** (operator skill, prime directive 3a). Present the commit (book/path, the call, the signer)
> and get a yes before it goes on-chain. **Sync** anchors inline → approve the commit. **Lazy** enqueues
> locally (no signing yet) → the approval happens at the **drain** (one decision for the queued batch).

**Sync vs lazy chain:**
- **Sync** (`async_chain=False`, default) — anchors on-chain inline; the write isn't "done" until the
  chain confirms. Use for interactive single writes where you want immediate on-chain finality.
- **Lazy** (`async_chain=True`) — writes locally + ENQUEUEs the chain anchoring to the outbox (no signing
  yet); returns fast (API-first). The chain catches up when a worker runs `drain_chain_writes` (a
  master-skill operate task / cron) — **that drain is where the signing + the operator's batch approval
  happen**. Use for batches / high throughput. Tell the user the commit is queued, not yet on-chain.

Two actants writing the same book are serialized by the commit-thread lock + the custodian CAS (the tree
can't be corrupted); a stale write is rejected and re-based.

### Remote write — a credential-less member who runs no infra (tier-2, over HTTP)

`stack.commit` above assumes you run the content Stack **locally** (you hold the content key + the actant
signer + a store) — that's **tier-1** (docs/content-plane-simplification.md §4): a creds-holder with direct
bucket I/O, the index never in the loop. This section is the **tier-2** path — a **member runs no infra**
(mnem-chain-acl, directive 8) and holds no bucket credentials: their client seals bytes and talks to the
custodian's hosted index + gateway over HTTP, the full permission cycle (§5). The index's ACL check now
resolves against the chain watcher's local channel-ACL table when the deployment runs
`INDEX_ACL_FROM_TABLE=1` (built §4/§5 item 1: `ops/watch-channels.py --index-db` projects a fail-stop,
finality-cursored ACL table; `GET /acl/status` exposes the lag gauges; `ops/index-acl.py status|resync` is
the operator CLI) — the check is O(1) against local state, never a per-request chain RPC, and **fails
closed** on cursor lag or a finality stall rather than falling back to a chain read. Where that env flag
isn't set, `/authorize-request` still works — it just pays the per-request chain query this table exists to
remove. Either way it is **two separate hops** — getting bytes onto storage is NOT the same as writing them
into the book:

1. **Bytes → storage.** The gateway (`:8066`) has a capability-gated push route `POST /<book>/objects` —
   **path-free**: POST the sealed bytes as the body, it content-addresses them and returns the derived kuri.
   The capability comes from the index's `POST /authorize-request` (the same R3 signed request — device
   token + delegation — used for reads; you qualify as a channel listener). A POST with **no
   `x-mnem-capability` header is the 401** you'll hit; `MS_CAPABILITY_KEY` is the INTERNAL index↔gateway
   HMAC secret and is never handed to a member.
2. **Bytes → the book (the real write).** Pushed bytes are **inert** until an **actant** anchors them
   on-chain — `arikuri_added(kuri, channel)` then the root/custodian-metadata update on an ad-hoc
   channel; on a commit+root-only channel the anchor alone makes them live (leaves are reachable
   from the anchored root, never individually marked — mnem-chain-acl "policy gate").
   Un-anchored blobs are orphans and get swept. **The chain, not the gateway, is the write ACL.**

> The blessed remote ingress is the index's **generic ingest surface** — `POST /books/{book}/ingest`
> (R3-signed, gated on the on-chain **actant** set; token kuri bound to `{"filer","params","items"}`) →
> `202 + ticket`, polled at `GET /books/{book}/ingest/{ticket}`; the deployment drains it with
> `ops/ingest.py drain` (each envelope's **filer** decides the write: `default` files items at their own
> `path`s, `timeline` makes a timeline post — `content.inbox`, docs/generic-ingress-plan.md). It wraps
> BOTH hops for the member: bytes land actant-gated and get filed + anchored by the drain. The gateway's
> direct push (hop 1) stays intra-deployment: it gates on *book + capability (listener)*, not the actant
> set — safe only because bytes are inert until anchored. `POST /timeline/{book}/posts` is the
> timeline-shaped wrapper kept for the iOS client.
>
> **Governance asks go the same way** — `filer="request"`: `ops/file-request.py --index <custodian's
> index> --book <request-book> --keyfile <join-keys.json> --kind create_book --target "<label>"` R3-signs and files your ask into
> the custodian's request book (status forced pending; you can only file in your own name — the drain
> enforces `requester` == the address the edge verified). Their request loop fulfils (`mnem-request-loop`).

### Git-push — when YOU are an actant (no drain, no waiting)

**You only wait for the custodian's drain on channels you are NOT an actant of.** On a channel you ARE an
actant of, you don't publish-first-and-wait — you write it yourself, exactly like **git** (this is the kilai
treebook model applied to the write path — the shared commit tail `content.commit_root`, reached via
`physical.inventory.PrincipalBook.anchor` / `Stack.anchor_book`, or via **mnem-kilai** itself for a staged local
worktree):

1. **fetch**  — load the channel's current on-chain `root_kuri` into a LOCAL treebook (empty for a fresh
   book): `book.load(mnembook.channel_custodian_metadata(channel))`. This is your commit base.
2. **commit** — `book.file(path, bytes, key=…, signer=you)` + cascade → a NEW `root_kuri` + the new sealed
   blobs, entirely OFFLINE. Nothing has touched the chain or the shared store yet (`git commit`).
3. **push**   — upload the new blobs to the **shared store** (the media gateway's `POST /<book>/objects`
   accept route, capability-gated — `content.transport.make_send` → `push.push_to_receivers`), so the
   content is durable + everyone-readable BEFORE the root that names it goes live (`git push`'s objects).
4. **anchor** — on an ad-hoc channel: take the per-channel commit lock (`request_commit_lock`, an
   actant), `add_arikuri` the leaf + commit, then `update_custodian_metadata(from=current_root,
   to=new_root)` — a **compare-and-swap** (git's fast-forward check: it fails if another actant moved
   the root; re-fetch + re-apply = `git rebase`). On a **commit+root-only** channel (metarium v5):
   the anchor is that ONE `update_custodian_metadata`, lock-free — the pallet writes commit+root
   arikuris itself with the CAS, and leaf `add_arikuri` would be rejected (`AdHocArikuriRejected`).

> **PUSH BEFORE ANCHOR — the orphan-safety invariant.** The blobs must be in the shared store *before* the
> root advances, or you anchor a root pointing at content only your local store holds (the ch9-class orphan,
> [[ch9-orphan-not-decryption]]). The anchor refuses to advance the root unless the blobs are durable first —
> `commit_root`'s `verify` gate (and, on the receiver-POST form, `push.push_to_receivers`'s complete-ACK check). This is
> the SAME content-first discipline as `publish_channel_config` (bytes → store → then the on-chain pointer).
> `ops/stream.py`'s local-stack path is the anti-pattern: it anchors against a LOCAL store, so a joiner's
> content is orphaned off the shared media — route its writes through the shared store (git-push) instead.

So: **actant → git-push yourself** (fetch/commit/push/anchor, no custodian in the loop). **Not an actant →
the ingress + drain** (publish-first; the custodian's actant anchors it). Both end at the same place — an
anchored root whose closure is in the shared store — but the actant never waits.

**If you ALSO hold a prefix-scoped SA — you are tier-1, and the push hop above changes shape.** An actant
who additionally holds a long-lived, prefix-scoped service account for `gs://<deployment>-content/<app>/`
(or otherwise runs where ADC reaches the bucket — e.g. a Cloud Run workload identity;
docs/content-plane-simplification.md §3/§4) is a **creds-holder**: the "push" hop becomes a **direct create
in the shared bucket** — the same `build_stack` cloud mode (`CloudObjectStoreBackend` over `gs://` +
per-book prefixing) any tier-1 runtime uses — not the gateway's `POST /<book>/objects` accept route, and
**the index is never in the loop for this write at all**, not even for capability minting. Anchoring is
unchanged: chain CAS over any RPC, no "master RPC" to reach. The **push-before-anchor discipline still
applies exactly as above** — an anchored root pointing at content your bucket write hasn't durably landed
is still the ch9-class orphan — but it is now enforced cheaply: the commit's pre-CAS gate is
**metadata-only** (HEAD each object in the closure, compare size + crc32c recorded at push — `verify_present_meta`,
docs/content-plane-simplification.md §6 step 8), not a full-closure download, so a tier-1 actant pays a
handful of HEADs, not a re-fetch, to know the push is safe to anchor over. Creates are
`ifGenerationMatch=0`-preconditioned (a collision is a detected conflict, a crc32c mismatch on a colliding
name is an alarm — never a silent clobber, never a silent no-op).

Keep the gateway path (above) for actants who do NOT hold bucket creds — it remains the correct, and only,
route for them.

## Retrieve

> **THE READ SURFACE IS THE MASTER INDEX — never a local one.** On a cloud-hosted deployment the ONE
> authoritative index runs on the content node (e.g. `https://index.<domain>`); it is watcher-maintained and
> is the source of truth for path→kuri and the anchored root. Resolve reads through IT:
> `GET <index>/books/<book_uuid>/list?folder=<path>` → take the leaf `kuri` → fetch the bytes BY KURI (raw for
> a PUBLIC leaf; via the signed `/authorize-request` capability + unseal for a sealed one — the shape
> `ops/read-correspondence.py` / `ops/collect-keys.py` use). Do **NOT** build a local sqlite `index_db` to
> read, and do **NOT** `book._tree.resolve()` / walk the tree against a freshly-built local index: a fresh
> local index has no root and returns a FALSE `"book is empty (nothing filed yet)"` for a leaf that is
> anchored and present on the master. A local index can only ever be an empty or stale shadow (there is
> exactly ONE master per channel — mnem-chain-acl). For a sealed leaf, unseal via the archiver's own context
> (`book.archiver.retrieve(kuri, channel, key=book.key)`) — never hand-roll `crypto.unseal` with a guessed
> context. Any throwaway `index_db` a script creates is noise to delete, never a read source. On a WRITE, the
> book root comes from the CHAIN (`stack.mnembook.channel_custodian_metadata(channel)`) and the write projects
> to the master via `MNEM_SHARED_INDEX_URL` + `pusher_from_env` — never a local index. (Chain for WHEN, master
> index for WHAT.)

- By path (programmatic): `data = stack.retrieve(book_uuid, path, channel_id, key=content_key)` — resolves
  path → kuri **through the master index** (above), fetches the sealed blob (integrity-checked), unseals with
  the key.
- Via the permalink (what a browser/QR hits): `:8066/<book_uuid>/objects/<path>` — the media server asks
  the index to authorize (listener gate + short-TTL capability), then serves sealed bytes or redirects;
  the client decrypts with the content key. The reader must be a **listener** on the channel.

Reads are always FRESH: opening a book syncs the in-memory tree to the latest root (the shared lookup-path
projection, else the on-chain anchored root), so a NEW user sees what others filed and a returning user
sees others' newer commits. The bytes can be served from ANY storage node that holds them (local / LAN /
cloud) — the gateway picks; the permalink is the same. (Operating the storage nodes + replicating content
to them is the master skill's job — `content.replicate` / `content.migrate`.)

**Cross-node + offline reality (what a retrieve actually does):**
- The reader's gateway resolves a kuri, then fetches it **in reach-tier order** — self (the local
  read-through cache) → LAN → public (`candidate_hosts` over `NodeInfoMap`) — **re-hashing each fetched blob**
  (content-addressing ⇒ any host's copy is interchangeable + tamper-evident) and caching it locally.
- A kuri that's **indexed but no online host serves it** returns **`SourceOffline`** (carrying the offline
  hosts), NOT a 404 — that's the deep-archive case: "this exists on drive X, currently offline — connect it."
  A genuine 404 means *not indexed* (no such content). Surface the difference to the user.
- A lite client doesn't have to TRUST a borrowed index: it can verify the resolution with a **Merkle path**
  (`content.proof.verify_resolution(root_kuri, path, folders)`) against the on-chain root, then fetch the
  verified kuri. Cross-OPERATOR reads carry a signed request (device key + delegation), not the HMAC cap.
- The **catalog** (the user's books + their decrypted metadata, `bootstrap.catalog`) is the agent's context:
  list books cheaply from the chain, load each book's metadata (fetch+decrypt, cached by metadata-kuri),
  then navigate/retrieve on demand — never load a whole book's content up front.

## List

`stack.list(book_uuid, channel_id, path="/")` → the folder's direct children (O(folder), one folder yObj
read). Walk the whole book with `content.navigate.walk_leaves(store, root_kuri)`.

## Permalink / QR

- `stack.permalink(book_uuid, path)` → the stable `:8066/<book>/objects/<path>` URL (stable across
  local/LAN/GCS backends).
- `content.qr.content_qr_png(server, book_uuid, path)` → a QR PNG of that permalink (refuses any
  non-permalink URL, so a kuri/backend URL can't be baked in). Physical-asset labels: `physical.labels`.

## Timeline (personal, publish-first photo timeline)

A timeline is its OWN book (provisioned by the master skill) — **one book TYPE among many, not a required
write surface.** Its layers are general: YFF (folder format) and MP (metadata policy) apply to any book, and
the publish-first ingress IS generic (`content.inbox` — timeline is one FILER on it; any book is written the
same way — `docs/generic-ingress-plan.md`). Posting into it IS the publish — broadcasting is a later
layer. Library: `content.timeline` / `content.yff` / `content.metadata_policy`; CLI: `ops/timeline.py`;
design: `docs/timeline-app-design.md`.

- `ops/timeline.py formats` / `policies` — print the registries FIRST and let the user CHOOSE:
  the YFF folder format is sized by expected posting frequency (YFF-1 weekly is the personal
  default; YFF-0 flat is refused) and the MP metadata policy decides what photo EXIF enters the
  book (MP-1 personal / MP-2 archive-verbatim / MP-3 no-location / MP-4 no-metadata).
- `start --book-uuid … --channel … --yff N [--policy MP-n]` — once per book; choices land in the
  manifest.
- `post --photo … [--posted-at ISO] [--caption …] [--policy MP-n]` — N photos, batch-ingested;
  `posted_at` is the USER'S chosen time (defaults to the photo's capture time — ask, don't assume);
  a stripping policy seals byte-cleaned photos, the kept tags ride the post yObj.
- `read` — posts by `posted_at`, newest first. `switch-format --yff N --effective-from ISO` — new
  epoch; NEVER retrofits old shards.

## What "getting it right" looks like

- You filed against an EXISTING deployment with the right book/channel + the signer's actant rights;
  you didn't provision or grant ACLs yourself (handed those to the master skill).
- The content key never leaked; the store holds only ciphertext.
- You reported the resulting `root_kuri` + `commit_kuri`, and — if `async_chain` — that the anchor is
  queued (drained later), not yet on-chain.
- Reads went through the listener gate; a non-listener was denied without learning whether the path
  exists.
