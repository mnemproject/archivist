---
name: mnem-archivist-operator
expose: custodian
description: >-
  Stand up and operate a content-archiving system for the long term — the
  chain-first archiving stack (a content tree + root_kuri anchored on a channel,
  sealed bytes, an index brain + a media-server gateway). The operator NAMES each
  system they run (a "deployment"); this skill keeps a registry of those named
  deployments and can run several, PERMANENTLY. Use this WHENEVER the user wants
  to: create + name an archive, check whether one of their deployments is healthy
  / what's provisioned, provision the missing pieces (chain, content storage,
  lookup-path index, media server, an inventory book), operate it (create
  books + on-chain ACLs, drain the chain-write outbox, serve content on :8066,
  manage principals + physical inventory), maintain it (health, key custody,
  backups, growth), or — rarely + deliberately — decommission one. ALSO use it
  for vague asks like "is my archive up", "set up an archive", "what archives do
  I have", "back up my archive". This is the INFRASTRUCTURE-ORCHESTRATION control
  plane; the day-to-day "file / retrieve a document" actions are the
  **mnem-archivist-file** sub-skill. It DELEGATES the chain layer to the
  metarium-chain-operator / metarium-chain-deployment skills, and DELEGATES the
  custodian devops pipeline — running the request processor, chain-listener,
  public intake, and intelligence loop as resident services — to the `mnem-arann` skill.
---

# archivist operator

> **The book/key architecture** (custodian vs operator vs app books, the per-book-key encryption
> flow, the join / create_app / request-process handover flows) is the channel-number-free abstract
> map in **mnem-chain-acl → references/book-architecture-and-flows.md** — read it to place any book.

> **Status (2026-06-26): the stack is BUILT + LIVE-VALIDATED.** The full data plane (read · write · replicate
> · follow · catalog), cross-node HTTP serving, and cross-operator auth are implemented + tested; both
> North-Star evals + two-actant concurrency PASS end-to-end across the real chain + index + media server on
> a **live Metarium solochain** (`ops/live-e2e-eval.py`).
> **Design of record:** `docs/architecture.md` (the model), `docs/build-log.md` (the realized slices),
> `docs/lookup-discovery-design.md` (cold-start walkthrough + the chain lookup). Read those for the how/why;
> this skill is the operator control plane over that stack.

The **control plane for running a content archive long-term.** This skill is meant to be
**transferable**: a new operator — with no prior context — picks it up to stand up and **permanently
run** their own archive. The operator NAMES each system they run (e.g. `family-archive`, `acme-vault`),
and — like `metarium-chain-operator` runs the chains it operates — this skill runs **any number of
named archiving deployments**. Every workflow funnels back to a durable record, the **deployment
registry**, so you never lose track of what's running, where the bytes live, and who holds the keys.

A *deployment* is one named, **persistent** instance of the stack assembled from the building blocks
below. The skill **delegates everything chain-side** to `metarium-chain-deployment` (engine) and
`metarium-chain-operator` (control plane); it is not tied to any one chain.

> **The chain + yettagam skills are bundled HERE.** They live in this repo's `skills/` and are installed
> together by `ops/install-skills.sh` — the suite is self-contained in this repo. Use the
> **locally-installed** bundled skills; do NOT look for them in any other repo. If a chain skill appears to
> resolve to a path OUTSIDE this repo, re-run `ops/install-skills.sh` to re-point the symlinks here.

> **⟳ Step 0 — self-update first (do this at the START of every invocation).** Before recalling the registry
> or doing anything else, refresh the suite from GitHub so you're running the latest folded skills + ops:
> run **`ops/self-update.sh`** (fast-forward pull of this repo + re-point the skill symlinks). It's safe +
> idempotent — it refuses to touch a dirty/diverged tree (warns + keeps the current checkout) and works
> offline. The installed skills are symlinks into `skills/`, so the pull refreshes their CONTENT in place;
> the re-install catches any newly added skill. **If the pull actually advanced HEAD, tell the operator the
> suite was updated and to restart the session so the new SKILL.md text is picked up**, then continue.

> **Not a production concern — our verification harness:** the acceptance eval lives in `ops/` of the
> `mnem-archivist` repo to **validate + improve this skill** — *ephemeral* infra, budget-capped,
> teardown-always. It is now FOUR evals (`ops/inventory-eval.py`, devnet-targetable via `EVAL_RPC` etc.,
> NEVER the live chain): **Eval 1 — chain liveness** (a fresh node boots; best block advances + GRANDPA
> finalizes ≥1 block); **Eval 2 — inventory accounted** (bootstrap the inventory channel +
> `set_principal_channel`, populate the seven folders, then `physical.census` proves the inventory is a
> COMPLETE, CONSISTENT census of what the deployment runs — every live address/service/storage has a
> record, every record is rightly-filed with closed-vocabulary edges that all resolve, and
> `find_principal(operator)` resolves the co-signed principal); **Eval 3 — inventory book valid**
> (`physical.integrity.book_integrity`: every catalogued yObj is schema-valid, and every edge to
> hardware/a location points at a yObj DEFINED IN THE BOOK — not a bare label or a missing reference); and
> **Eval 4 — no local-only state** (`physical.integrity.chain_durable`: the book is ANCHORED — local root ==
> on-chain custodian_metadata — so nothing about the operator lives only in local memory/disk; a cold
> machine rebuilds the whole inventory from the chain alone). This **replaces the old data-plane Evals
> 1-4** (file→commit→anchor→serve→decrypt, multi-principal ACL, two-actant concurrency), which remain in
> `ops/live-e2e-eval.py` for reference but are no longer the acceptance gate. A real operator running a
> permanent archive does NOT do these — they provision once and operate. Don't import the ephemeral/eval
> framing into production use.

## A comprehensive skill suite + the repos it drives (do this first if you just cloned)

This repo ships the **whole operator suite** — `skills/` bundles the archivist skills AND the chain +
yettagam skills, so a recipient installs everything from one place (no separate chain-skill install):

| bundled skill (`skills/`, installed by `ops/install-skills.sh`) | for |
|---|---|
| **mnem-archivist-operator** / **mnem-archivist-file** | the archive control plane + the day-to-day file/retrieve actant |
| **metarium-chain-operator** / **metarium-chain-deployment** / **mnem-chain-acl** | the CHAIN layer this skill delegates to (build/deploy/operate/govern a chain; the mnembook on-chain ACL) |
| **yettagam-software-design** / **yettagam-yip-governance** / **yettagam-yip-submission** | designing yObjs/yTypes + publishing types to the open schema |
| **mnem-chat-triage** / **mnem-chat-triage-administrator** | the self-improvement loop (permanent internal infra within the subnet) — the `chat_triage_agent` analyses operators' conversations → PRs improving this operator skill + tooling; the `chat_triage_administrator_agent` analyses the triage agent's own sessions → improves the triage skill. Run by those agents, NOT the operator. |
| **mnem-request-loop** | the on-chain governance request processor — ONE parameterized loop skill, instanced per authority (sudo over its request book, each custodian over theirs), fulfilling only its tier's `kind`s by presenting each extrinsic for approval (never auto-signing). |
| **mnem-arann** | the custodian DEVOPS app — installs + runs the request processor / chain-listener / public intake / intelligence loop / spool drains / supervision as **resident** services (launchd/systemd, reboot-durable). The operator (this skill) PROVISIONS the request book + intake channel + agent records; **mnem-arann RUNS them**. It defers the per-request governance judgement to `mnem-request-loop`. |
| **mnem-custodian-decommission** / **mnem-sudo-decommission** / **mnem-restore** | the deployment lifecycle's teardown + recovery — a custodian archives its subtree to disk + reports up; sudo (gated on all custodians reporting) writes the restore bundle + stops the chain; restore restarts from the bundle. NO chain-state mutation → restore is a plain restart. Reuse mnem-accession / replicate_book / fixity / the request-book protocol. |
| **mnem-troubleshooter** | the custodian's BREAK-GLASS repair bench — as the CONFIGURATOR of your subtree's channels, TEMPORARILY seat a key (your own or an ephemeral one) to complete a partial fulfilment, deliver a stranded key, reconcile a chain↔projection divergence, or read/anchor a book you configure but aren't seated on, then REMOVE the seat + restore the ACL. Reversible, presented-for-approval, audited; distinguishes a temp seat (remove after) from a provisioning seat (keep — e.g. the custodian on a member's principal book for ongoing key delivery). |
| **mnem-application-installer** | the ENROLLMENT act: install an app INSTANCE = its artifact (skill + book type + filer + wire kit) + its CONNECTION CONFIG (the ONE index+media endpoint it binds to, book coordinates, keys), allocated WITH the custodian. Same config local+cloud → the configured endpoint is the master (resolves master-data). Files the install record (`install_skill`), wires the deployment + restarts a service ONLY where the app demands it (default: none — a new book under a running endpoint needs no restart). Complements **mnem-application-creator** (builds the TYPE) and this skill (provisions infra + allocates endpoints + owns scaling). |

> **The operator/mnem-arann boundary — PROVISION here, RUN there.** This skill provisions the archive + its
> governance surface ONCE (the request book, the intake channel, the agent records, keys + custody); **mnem-arann**
> is the custodian's control panel that keeps the pipeline RUNNING (install once, resident, reboot-durable —
> the processor, listener, intake, intelligence loop, drains, supervision). So when the user asks to
> run/start/stop/check those services — or "why didn't a request auto-fulfil / is my automation up" — that's
> **mnem-arann**, not this skill. Don't duplicate mnem-arann's resident-install guidance here; provision, then hand off.

It is **largely self-contained**: the Python services + the gateway source ship here; only the chain SDK is
fetched (forked from the public template — it's too big to vendor). The recipient gets:

| code | role | obtain |
|---|---|---|
| **mnem-archivist** (this repo) | Python services + the whole skill suite | `ops/setup.sh` (a .venv per service) |
| **mnem-media-server** | the Rust `:8066` content gateway | **bundled** at `vendor/mnem-media-server/` → copy into this deployment's workspace, fork it, `cargo build` |
| **the chain** | a Metarium solochain to anchor on | **fork the public template [`MetariumProject/Metarium`](https://github.com/MetariumProject/Metarium)** (GPL-3.0, pre-wired with `pallet-metarium`) → name your chain → deploy via the bundled chain skills. Never a live chain's repo. |
| **yettagam** (`yettagam-net-website`) | the open schema / yTypes content validates against | clone (public, read-only) |

> **Fork-first (prime directive 6):** these are *per-deployment* forks. Standing up a second archive means a
> second fork set in its own workspace — never point a new setup at the repos a running deployment builds from.

```bash
# from this repo, once (see skills/README.md for the full quickstart):
ops/setup.sh                              # a .venv per service (editable, with test deps)
ops/install-skills.sh                     # symlink ALL skills/* into ~/.claude/skills/ (one comprehensive suite)
(cd vendor/mnem-media-server && cargo build)  # the bundled gateway binary (verify it builds)
ops/test-all.sh                           # confirm green

# thereafter, at the START of every operating session (Step 0 above) — pull latest + refresh skills:
ops/self-update.sh                        # ff-only git pull + re-point skill symlinks (safe, idempotent)
```

Then, **per deployment** (a NEW deployment ⇒ a NEW fork set — prime directive 6, never reuse a live
deployment's repos): a **chain** to anchor on (your own chain fork, or stand one up via the bundled chain
skills as **≥2 validators + an archive node**), **storage** (a directory, or an object-store bucket +
credentials), and a **content key** (the read boundary) + actant **signer key(s)**, kept in your own custody.
(The archive is permanent, so its chain is too.)

## Prime directives (read first — non-negotiable)

1. **Self-update, then recall, then inventory, then provision.** Run **`ops/self-update.sh`** first (Step 0
   — pull latest + refresh skill symlinks) so you operate the newest suite; then recall the deployment
   registry and run **Workflow 0** for the target system — never stand up blindly; provision only what
   `preflight` says is missing. *(Self-update is optional — if it's denied/blocked or offline, note it and
   carry on; never let it stall the task.)*
   **WHOAMI-FIRST — the operator's first identity act.** The FIRST thing you do for any operator is resolve
   its **whoami** (read `/whoami.yobj` from the principal book) or, if none exists, **DEFINE one**.
   Everything derives from it: who your custodian is + how to reach them (`custodian.request_book`), and how
   to reach the chain using PUBLIC endpoints — **READ** via `deployment.content_index`, **ANCHOR (write)**
   by signing locally + POSTing to `deployment.relay_url` (the keyless relay; the private `rpc` is NOT the
   remote path), **PUSH** bytes to `deployment.media`. It also fixes your LOCAL key-vault path
   (`content.whoami.vault_path_for` → `~/.mnem/<deployment>/<addr>/`, unique per operator). Full model:
   `references/operator-whoami.md`.
   **EXCEPTION — JOINING an archive someone else runs:** there's nothing to recall or provision, so do NOT
   get stuck on the registry (it starts **empty** for a new joiner — that's expected, not an error). Route
   straight to **Workflow 1b** and its **step 1: produce your join package**. "join an existing archive",
   "I was invited to one", "connect me to <name>" all mean Workflow 1b — go there first.
2. **Never disturb LIVE infrastructure.** A deployment's record marks what's PRODUCTION. For the chain,
   "which nodes are live and must not be touched" comes from the **chain operator's registry** — ask
   that skill; never start/stop/delete a chain's production nodes.
3. **Confirm before significant or irreversible action on the operator's behalf.** Provisioning that
   incurs real cloud cost, or anything destructive (decommission, delete storage), is the operator's
   call — confirm first.
3a. **Every extrinsic signed with the operator's key is an explicit operator decision — never auto-sign.**
   Signing with their key (actant, custodian, scribe, OR sudo) commits an authoritative, on-chain,
   irreversible act, so **before** `create_signed_extrinsic` + `submit_extrinsic`, present a decision:
   **the exact call** (e.g. `arikuri_added`, `channel_custodian_metadata_updated`,
   `channel_adhoc_arikuri_policy_set` (the v5 commit+root-only flip — changes the channel's whole write
   discipline), `node_added_to_channel_actant_set`, `sudo.sudo(...)`), **its params, which key signs, the on-chain effect**, and for sudo/funding/upgrades the
   cost + irreversibility — then get a yes. This covers create-channel, grant/revoke, commit/anchor, set
   node info, outbox **drain** (approve the batch: "sign + submit these N queued writes"), and every sudo
   call. Reads (queries, the status panel) never sign and need no approval. Never sign silently or batch-sign
   without the operator seeing what they're authorizing. **Batch integrity:** before signing a multi-call
   batch, **dry-compose ALL of them first** (validate every call name + param) — a wrong param in call #3
   must not leave calls #1–2 already on-chain (the hybrid-cloud run hit exactly this: an `add_validator`
   param typo after the fund + `setKeys` had already landed). Compose-all-then-sign; if a compose fails,
   nothing was signed.
   **Enforced in code (two modes):** the chain client + `build_stack` take a signing mode. **Manual**
   (`auto_sign=False` + an `approver(call, params, signer)`; `connect()` defaults to manual) refuses to sign
   without approval → `ApprovalDenied`. **Auto** (`auto_sign=True`) signs without per-extrinsic approval, for
   trusted/unattended operation the operator explicitly opted into (e.g. a cron outbox-drain). **Default to
   manual; switch to auto only on the operator's explicit say-so** — and tell them it's on. Every signed
   extrinsic is recorded to the client's `audit` (call · params · signer address · mode) in both modes.
4. **Sealed bytes, three gates.** Content is encrypted at rest; the gateway only moves ciphertext.
   Identity (media-server session) / content-authz (index → short-TTL capability over the on-chain
   listener set) / decryption (the client's content key) are SEPARATE — never collapse them.
5. **Record every named deployment + change.** Write the deployment record (below) to the registry so
   the next invocation — possibly by a different operator — isn't blind.
6. **Fork-first — one repo set per deployment, never reuse another's.** A new archive is NEW
   infrastructure, not a re-run of an existing one. **Fork the dependent repos into the operator's own
   GitHub and clone the fork into a workspace dedicated to THIS deployment** — never build/deploy a new
   setup out of a repo that already runs live infrastructure (a stray `cargo build`, branch, or config edit
   there can clobber it). The chain is obtained the same way: **fork the public template
   [`MetariumProject/Metarium`](https://github.com/MetariumProject/Metarium)** (pre-wired with
   `pallet-metarium`) and deploy via `metarium-chain-deployment`. **Name the fork after the chain** — the
   forked repo is named with the chain id the user entered (`gh repo fork … --fork-name <chain-id>`), not
   left as `Metarium`; you also rename `spec_name`/`impl_name` to that same `<chain-id>`.
   One deployment ↔ one fork set ↔ one node topology; the registry records which fork + commit it runs.
7. **Talk to the operator in BOOKS, never CHANNELS.** A `mnembook` (or just **book**) is the user-facing
   unit — the inventory book, a content book. **`channel` is the on-chain / blockchain implementation name;
   it must NOT appear in user-facing language** (don't say "create a channel", "channel 1", "channel 2",
   "the inventory channel"). Say "the inventory **book**", "a new content **book**", "your books". (The code
   + chain still use `channel_id`/`create_channel` internally — that's fine; this is about how you SPEAK to
   the operator.) Likewise prefer **permalink** over raw kuris when showing the operator where content lives.

## How the stack actually works (the realized model — full detail in `docs/architecture.md`)

- **The chain is the SOLE coordinator + a public skeleton.** It stores only pointers + reachability: kuris
  (hashes, not data), the ACL (`actants`/`listeners`), `NodeInfoMap` (host IPs), the bookUUID, membership,
  the commit-thread lock. **Everything with meaning is sealed content fetched by kuri behind auth** — the
  descriptive metadata, the functional_metadata, the folder yObjs, the leaves — decrypted with one per-book
  read key. Privacy ladder: a non-listener sees a book *exists* + *where* it's hosted, nothing more.
- **Nodes are self-contained; there is NO remote index tier.** Each node has a local lite index (a
  rebuildable cache: the lookup-path projection + a tiered catalog of the user's books) + a content store +
  a write outbox + a chain client. **Permanent nodes** (an actant/listener with a published IP) follow the
  chain, replay each commit-delta into their index + `sync_tree` the content, and expose a gateway; **lite
  clients** are ephemeral + wipeable, borrow a permanent node, and **verify** every answer (content-address
  re-hash + a Merkle path against the on-chain root → trustless).
  **Which channels an index+media pair serves is a HOSTING choice, not architecture.** A custodian runs
  many channels; one pair can serve them all, or a channel can have a dedicated pair — and because both
  the index (replay the chain) and the content store (replicate by kuri) rebuild from chain truth, the
  mapping is changeable at any time with no code changes. Readers don't care: discovery is
  `candidate_hosts(channel)` off the on-chain `NodeInfoMap`, so a channel that moves servers stays
  reachable once the new host is published.
- **Write = lock-first, pre-stage-then-anchor** (ad-hoc channels; on a commit+root-only channel,
  metarium v5, there is NO lock — pre-stage, then the single CAS-anchoring extrinsic). Lock the commit
  thread → arrange the tree → push the
  commit-delta to N "ready" receivers (content-verified, advisory) → CAS-anchor the new `root_kuri`. The
  **bulk** (leaves) replicates outside the lock or not at all (deep archive); the **structure**
  (folders + commit) is small + always replicated, so a book stays browseable.
- **Read = discover → fetch-by-kuri → verify → cache → decrypt.** `candidate_hosts(channel)` (actants ∪
  listeners ∩ `NodeInfoMap`) in reach-tier order (self cache → LAN/mDNS → public); the read-through cache
  re-hashes + caches; a kuri that's indexed but unreachable returns **`SourceOffline`** (deep archive: "on
  drive X, currently offline"), distinct from a 404.
- **Two auth paths.** Intra-deployment: the index mints a short-TTL **HMAC capability** the media server
  verifies offline. Cross-OPERATOR: a **signed request** — a generic device key signs each request, a
  one-time chain-rooted **delegation** vouches for it, the host checks the on-chain ACL itself (no shared
  secret; the precious chain key never signs a request). Sealed bytes are defense-in-depth either way.
- **Replication is advisory** — never blocks a write: **1 copy = at risk, 2 = good, 3 = best** (optional).
  The skill reports the copy count + recommends raising it.

## Identity & inventory — the operator's custody graph (full model in `docs/identity-and-inventory.md`)

Who you are and what you run live in **one inventory book** — itself just a channel; the `index`+`media`
that serve it ARE the "inventory service" (no separate daemon). The inventory book is **a TreeBook with the
`inventoryBook` taxonomy** — its folder convention is DATA, not code: the seven folders, the ytype→folder
routing, and the per-folder shard strategy are LOADED from a bundled, versioned taxonomy snapshot
(`services/content/content/taxonomies/inventoryBook.taxonomy.json`), the same shape as the yObj-schema
bundle. Seven sharded folders of sealed yObjs:
**`principals/`** (co-signed multi-key identity — each address signs the `principal_id`), **`addresses/`**
(ss58 keys + class control|operational + lifecycle), **`devices/`** (machines, wallets — one folder, a
`device_kind` discriminator), **`services/`** (validator/index/media/coordinator — sole owner of node-role),
**`locations/`** (rack/room/site/region/safe — nestable), **`storage/`** (where content BYTES live: buckets,
disks, vaults, tapes), **`credentials/`** (off-box NON-ss58 secret custody: seeds, node keys,
GRANDPA/session/SA/deploy/DNS/TLS — the part most dangerous to lose).

- **Function decides the folder.** A disk that holds content is `custody:storedOn` → `storage/`; a disk
  that holds a key is `custody:sealedOn` → `devices/`. One object, one folder (enforced — re-filing under a
  second folder raises `AlreadyCataloguedError`). **Storage ≠ location:** storage holds *bytes*, a location
  is a *place* — storage sits `spatial:within` a location (`book → custody:storedOn → storage →
  spatial:within → location`).
- **Resolution is one on-chain map read (SHIPPED):** `PrincipalChannelOf[address] → channel` (self-keyed,
  no purpose tag/directory/channel-1 convention; baked into the metarium template from genesis; an **empty
  entry = "inventory not bootstrapped yet"** → onboarding). `find_principal(address, …)` reads that channel
  for the verified principal. Inventory is **per-operator** (N=1 is just one operator); each address
  resolves only to its own — see **mnem-chain-acl**.
- **Who & what is where — self-declared identity + auto-filled devices.** A principal carries a SELF-DECLARED
  `profile` (the human/org behind the keys, GECOS-like: full_name/email/role/organization/contact —
  `build_principal(..., profile=…)`; self-asserted, NOT chain-verified — only the key proofs are). A device
  is auto-filled from its host (`physical.hostinfo.host_facts()` → `build_device(**facts)`: hostname/os/
  make/model). With both + the `spatial:within` location edges, the operator status panel's Infrastructure
  section answers **who** (principal + role), **what** (device + os/model), and **where** (its location).
  (`profile` + richer device facts are pending graduation to declared schema fields via a YIP.)
- **Sensitivity tiering (optional privacy split).** A channel has one read-ACL, so an operator can run TWO
  inventory channels: a **PUBLIC** one (`principals/addresses/services` — the one in the map, so identity
  resolves) and a **PRIVATE** one (`devices/locations/storage/credentials` — where hardware lives, kept
  dark). `physical/tiered.py` routes by folder tier; single-channel is the default.
- **Scope boundary — keep the inventory PURE.** It is *infrastructure* (what runs/holds the archive).
  Things the archive is *about* (artwork, posters, paper certificates, the property itself) are
  **content/collection books**, a different registry sharing the same toolkit (object yObj + QR permalink +
  location + mnembook). A TLS cert is infra → `credentials/`; a painting is a subject → a content book. (The
  one sanctioned non-infra resident is the operator's OWN **`conversations/`** log — see below — sealed
  content in their own book, kept in its own folder away from the 7 infra folders; the census ignores it.)
- **Archive the conversation into the operator's own book (checkpoint the transcript).** After a meaningful
  point in a session — a completed task, a decision worth keeping, before context runs out, or at session
  end — save the transcript as SEALED CONTENT in the operator's inventory book:
  `stack.inventory.file_conversation(<conversationUUID>, <transcript_md>, signer=…, committed_at=…,
  date="<YYYY-MM-DD>")`. It files a `/ytypes/document/` leaf (sealed bytes + `source.ypath`) at
  **`conversations/<YYYY-MM>/<DD>/<conversationUUID>.md`** and anchors — **no different from how media
  content is stored**, so it replicates + fixity-checks like any content. Re-filing the same UUID supersedes
  (a longer transcript replaces the checkpoint); `read_conversation(path)` reads it back decrypted. It lives
  alongside (never inside) the infra folders, so `assets_by_folder`/the census/reconcile don't see it.
  - **Every agent saves to its OWN book — the universal rule.** This isn't only the person-operator: EVERY
    address that acts (the chat_triage_agent, a governor running `mnem-request-loop`, any actant) files its own
    sessions into its OWN book (at minimum, its conversations live there) — sealed, with its own key, signed by
    its own key (`configurator == signer`). It is **permanent infrastructure inside the subnet boundary**, not
    a temporary measure. Headless, `ops/save-conversation.py --book-uuid … --channel … --session-uuid …
    --transcript … --date …` wraps `file_conversation` for an agent/operator running unattended.
  - **Ask for feedback before saving (optional).** Just before filing, invite a quick rating — *"Rate this
    session 1–5? Any notes?"* — and pass it through: `file_conversation(…, rating=<1-5>, notes="…")`. Both
    are **optional** — if they'd rather not, skip them (save with no feedback). It's stored as a small YAML
    frontmatter on the transcript so the triage loop can read the score. (Out-of-range rating is rejected.)
  - **After a session is saved, gently suggest a NEW session if they keep going.** Once a conversation has
    been saved (a checkpoint/end) and the operator continues chatting, **politely** note that a fresh session
    keeps cleaner transcript boundaries (and the triage loop processes whole sessions) — *"this session's
    already saved; want to start a fresh one? happy to keep going here either way."* **Don't fight it** — if
    they continue, that's fine; just **save again** when the continuation reaches its own checkpoint (re-file
    the same UUID to supersede, or a new UUID for the continued stretch).
  - **When the session's work is a code change to this repo, the session boundary IS the PR boundary.** Per
    the **PR ↔ conversation convention** (`skills/README.md`): one saved conversation ⇄ one PR, and that PR
    is **not merged until this conversation is saved** (or the author explicitly declines to save). A fresh
    session (above) is therefore a fresh PR; the same session keeps committing to the same PR.
- **The `chat_triage_agent` — the archive's analysis agent, a LISTENER on every book.** A NEW archive's
  founding setup mints, alongside the sudo/operator key, a **separate `chat_triage_agent` identity** (its own
  sr25519 address — Workflow 1) recorded in the founding operator's inventory. Its job: read the operators'
  books and, on a loop, propose PRs to `mnem-archivist` that improve the skill + tooling from what the
  transcripts reveal. **Grant it as a LISTENER on EVERY book — not just the inventory** (the inventory carries
  the `conversations/`; the content books carry the *changes that followed the chat*, so the agent can
  correlate the two). A listener grant is the READ-ACL half; on a **single-key** deployment the one content
  key it's handed covers every book, so the grant alone suffices, but on a **per-book-key** deployment the
  agent must ALSO hold each book's key (sealed to it like any reader — a per-book-key rollout concern). This is **automatic**: set the
  address on the stack (`stack.triage_agent = <addr>`, or `build_stack(…, triage_agent=<addr>)`) once it's
  minted, and **every `create_book`/`create_principal_book` thereafter auto-adds it as a listener** (read
  only — never an actant; it analyses, never writes). It is the host's agent key, so the host records its
  *address* in `addresses/`; a joining operator only GRANTS it (foreign key → on-chain listener, never filed
  in their own `addresses/` — the purity rule). **The loop itself (run later)** reads each book's new
  transcripts with `inventory.list_conversations(after=<last uuid it processed>)` — the agent tracks the
  last-processed `conversationUUID` per inventory book **locally** (not on-chain), so each cycle resumes
  exactly where it left off — analyzes them + the content diffs, and opens improvement PRs against this repo.
  The loop logic lives in the **`mnem-chat-triage`** skill (only that agent runs it; it writes its own
  analysis sessions to its OWN conversation book — Workflow 1 step 7). A second tier supervises it: the
  **`chat_triage_administrator_agent`** runs **`mnem-chat-triage-administrator`**, reading the triage agent's
  sessions to (a) **score each PR the triage agent opened on 4 axes** (design/philosophy, originality,
  functionality, craft — 0-1 each) and **auto-merge it to `main` iff the total > 3.9** (else human review),
  and (b) improve ONLY the triage skill + its tools. So the triage agent improves the *operator*, and the
  administrator both **gates** and improves the *triage agent* — it is the only agent that merges to `main`.
  **Consent (a knowing choice, not a beta concession):** the triaging + the conversations it reads live
  entirely WITHIN the subnet boundary (op-1's chain + governance, no cross-network hop), so this is PERMANENT
  internal infrastructure — saving conversations to the inventory book and the loops that read them are core
  features, not temporary. Still, granting the triage agent read across a *different* operator's books is a
  visibility choice, so a JOINING operator consents to it **explicitly + knowingly** (Workflow 1b makes it its
  own decision — framed as part of the shared-infra model). The founder's own books are their own call; the
  consent gate is for operators handing visibility to someone else's agent.
- Edges are embedded **one-direction** pointers from a **closed, validator-enforced** predicate set
  (`content/predicates.py` — a typo/free-text predicate is rejected before sealing); **never cache a
  derived field in an immutable yObj** — read authoritative facts live (node-role from `services/`, ACL
  from the chain).
- **One create gate, one validate gate, one browse tool — never hand-roll a yObj.** Build EVERY record
  through `content.factory.make_yobj(ytype, **fields)` (the registry over `build_principal/address/storage/
  location/credential/service/device`); it's validated by `content.schema.validate_yobj` — full `base ⊕ …
  ⊕ type` schema + closed predicates — which `PrincipalBook.put_asset` ENFORCES before sealing (a hand-rolled
  dict missing `uuid`/`service_kind` is rejected, a real-run lesson). Browse/show/census any book with
  **`ops/book.py`** (over `content.inspect`: structure is plaintext, leaves are sealed) — don't re-author a
  browse script. The schema is a bundled, versioned snapshot that ships in the mnem-core wheel (`mnem_core/schemas/yettagam/`); refresh it with
  `ops/mirror-schema.py` (it writes into a mnem-core-dev checkout, `MNEM_CORE_CHECKOUT`, then a mnem-core-dev PR and a new pinned wheel released on mnemproject/mnem-core) after a YIP (see **yettagam-yip-governance**), and a drift test fails if it's stale.
- **A book's FOLDER CONVENTION is its taxonomy — read it, never hardcode it.** A book TYPE's folder
  structure (named folders, ytype→folder routing, per-folder shard strategy, once-only/placement rules) is
  versioned DATA in the [`mnemproject/taxonomy`](https://github.com/mnemproject/taxonomy) repo, bundled
  in-repo at `content/taxonomies/<bookType>.taxonomy.json` and loaded by `content.taxonomy.load_taxonomy(
  book_type)` — `inventoryBook` (the well-known 7 folders, loaded by `physical/inventory.py`),
  `propertyBook`, more later. So **to know where a yObj is filed, read the book's taxonomy**, don't assume.
  **Update flow (identical to the yObj-schema re-mirror):** edit the taxonomy upstream → bump its `$version`
  → `TAXONOMY_CHECKOUT=~/Projects/taxonomy ops/mirror-taxonomy.py` (refresh the bundle; `--check` for CI
  drift) → the new convention applies to all future tree creation/updates. A widening (add a folder / a
  ytype mapping) is mirror-only; a breaking rename is caught by the physical tests + the bundle drift test.
- **Preservation lives in `storage/`.** The disk-lifecycle verbs — accession (+ QR), verify (fixity),
  replicate, migrate, offline/online — each file a new immutable storage-record version; durability =
  **≥ 2 replicas · verify-before-release · fixity cadence**. Detail + the panel alerts → **mnem-accession**.
- **A custodian holds its DOMAIN NAME(s) — DNS control IS custody.** A custodian serves its archive under
  one or more domains: the media server, public RPC, and join inbox live at `*.<domain>` (e.g.
  `media.mnem.com`, `rpc.mnem.com`). "Holding the domain" means holding **DNS zone control** — the registrar
  *and* the DNS provider (e.g. a Cloudflare zone). Losing it silently breaks every served URL and lets someone
  impersonate the archive, so it ranks alongside key custody. Record it in TWO places: the **domain(s) +
  serving hostnames** in the deployment registry's `domain:` field (and the hostnames as `service` endpoints),
  and the **DNS zone-control credential** (Cloudflare API token / registrar login) in the inventory's
  **`credentials/`** folder — DNS is already a sanctioned credential kind there, and like every secret it lives
  off-repo/off-GCS (custody pointer only). One custodian may hold several domains; each is its own credential +
  registry entry. **Verify control the cheap way first** — `dig NS <domain>` must point at your DNS account —
  then confirm you actually have an API token before promising programmatic edits (owning the zone ≠ having a
  token on the box; the two are separate facts, so state them separately).
- **The `domain_mapping` registry — the custodian's inventory records every resource→host mapping** (the
  custodian controls the root domain, so its book is the AUTHORITY over what URL points where;
  `physical.domain_mapping`, filed under `domain_mappings/`, twin of the `cloudrun_service` record). One
  record per host: `{host, resource_id, root_domain, tier, status, target?, mapping_kind?, dns_record_id?}`,
  identity = a deterministic uuid5 of the normalized host. **Default `tier="testnet"` (freely mutable —
  dev re-maps at will); promoting to `tier="mainnet"` FREEZES the URL PERMANENTLY** (immutable + append-only
  — no re-map, no retire, no demote; promotion is one-way). The gate (`check_mapping_change`) is re-checked
  at FILE time. The deployment registry's `domain:` field + the live DNS records become **PROJECTIONS** of
  these book records, never a parallel truth. `PrincipalBook.file_domain_mapping` (pass `held_domains` — the
  apexes you actually hold) / `commission_domain_mapping` (DNS act + record atomic). Every `publish_application`
  files one (testnet). Full model → **docs/domain-and-branding-design.md** (which also records the planned
  `product` naming manifest + the verified-rebrand skill). **Everything starts testnet; mainnet URLs are permanent.**
  > **MULTI-DOMAIN — every held apex is a FIRST-CLASS `held_domain` record** (`physical.held_domain`,
  > filed under `held_domains/`, identity = uuid5 on the normalized apex; one record per apex, re-file
  > supersedes). **Adding an apex = `commission_held_domain(inventory, apex=…, verify=…, signer=…,
  > committed_at=…)`** — `verify()` proves zone control FIRST (`GET /zones?name=<apex>` with that zone's
  > token; owning the zone ≠ having a token, so verify both), then the record files + anchors atomically.
  > Each apex is a separate **Cloudflare zone with its OWN API token**, recorded as a `credentials/`
  > `dns_token` record and REFERENCED from `held_domain.credentials` (capability → credential uuid —
  > custody pointers, never bytes); use the RIGHT token per apex at publish/retire. The gate's held set
  > now assembles itself: `PrincipalBook.held_domains()` = registered active `held_domain` apexes +
  > the principal `default_domain` + active mapping roots — a second apex needs NO explicit
  > `held_domains={apex}` assertion at its first publish once registered. `fulfil_retire_domain`
  > defaults its held set from the book. **Releasing an apex** (`status="released"`) is gated: an apex
  > with ACTIVE MAINNET mappings under it can never be released — mainnet URL permanence extends upward.
  > The record also carries the apex's `email` block (`mail_domain`, `routing`, `mx_cutover_at`) — the
  > envelope service's per-apex mail state (docs/envelope-build-plan.md). A mainnet binding under any
  > held apex is still permanent (the permanence gate).
- **The inventory BOOK is the source of truth — file + ANCHOR on every provisioning (be aggressive).** The
  on-chain book (`PrincipalChannelOf → channel → custodian_metadata → root`), NOT the local panel, is
  authoritative. The moment you provision *anything* — a cloud VM, a bucket, a validator, a new address, a
  region, a key — **file its yObj into the inventory book and `anchor()`**, in the same step, before you
  consider the action done. The panel (`OPERATOR_STATUS.md` / `inventory.json`) is a **projection** of the
  anchored book, never a parallel record. A real cloud run's failure mode was exactly this: it
  grew the infra + updated the panel but left the book saying single-node/single-copy. Helpers:
  `physical.bootstrap.bootstrap_inventory(..., committed_at=…)` (initial set, ordered + anchored) and
  **`physical.bootstrap.record_growth(inventory, signer=…, committed_at=…, devices=…, storage=…, services=…,
  addresses=…, locations=…, credentials=…)`** (incremental growth, ordered + anchored once). `put_asset`
  alone files locally + cascades but does **NOT** anchor — always follow a batch with `anchor()` (or use the
  helpers, which anchor for you). A divergence between panel and book is a bug, surfaced by the reconcile
  check (Workflow 0).
  - **⚠️ `resume()` FIRST — before ANY `put_asset`/`record_growth`/`anchor()` on an EXISTING book.** A freshly
    `build_stack`-ed inventory book starts with an EMPTY in-memory tree; if you file + `anchor()` without
    loading the current state, the first anchor writes a root that DOESN'T include the records already on
    chain — it **ORPHANS every existing record** (they vanish from the book's root, recoverable only by
    re-anchoring from the real root). So right after `build_stack`, call **`inventory.resume()`** (loads the
    on-chain `custodian_metadata` root into the tree) BEFORE the first write. The `bootstrap_inventory`/
    `record_growth` helpers assume a resumed (or brand-new) book — on an existing one, resume, then grow.
  - **⚠️ Recording in the deployment REGISTRY (`deployment.json`) is NOT filing to the inventory book.** The
    registry is a local pointer cache (which chains/deployments exist, where things live); the inventory BOOK
    (on-chain, anchored) is the source of truth. "I updated `deployment.json`" does **not** satisfy commission
    — file the yObj into the owning authority's inventory (sudo's fleet → its inventory; the custodian's
    content plane / buckets / domain-DNS credential → the custodian's inventory) and `anchor()`. A real
    session commissioned a content node + intake + two buckets + the Cloudflare DNS token and recorded them
    only in `deployment.json`; the books stayed empty until an operator asked "did you update the inventory
    book?". File to the BOOK, as you commission — not the registry, not at the end.

## The deployment registry (durable record per named archive)

```
name:          <ARCHIVE name — operator-chosen, e.g. family-archive>
mode:          local | cloud
target:        local | gcp | hybrid   (an arann deployment — WHERE it runs; docs/arann-local-plan.md §2.2)
where:         <per component, for hybrid: chain / object store / index / services / names → local | gcp>
chain:         <CHAIN name + RPC url>   (the chain this archive anchors on — its OWN name, NOT the archive name)
domain:        <FQDN(s) the custodian serves under + DNS provider/zone — e.g. mnem.com via Cloudflare>
                 (the custodian HOLDS this domain; served hostnames are *.domain; DNS zone-control token → inventory credentials/)
storage:       <dir | object-store URI: gs:// (GCS) / s3:// (S3) / az:// (Blob) …>
index:         <sqlite path>
media_server:  <:8066 endpoint>
channels:      <inventory + book→channel bindings>
keys:          <custody pointer — never the secret material>
```

## Routing — pick the workflow

| The user wants… | Go to |
|---|---|
| "what's running / my address / what block / which ports / is <x> up?" (transparency) | **the Operator status panel** (regenerate + show) |
| "what archives do I have?", "is <name> up?", health | **Workflow 0 — Recall & inventory** |
| "who am I / where are my keys / what infra do I run?" (the identity model) | **Identity & inventory** (above) — resolve `PrincipalChannelOf[addr]`, read the inventory book |
| "create / set up an archive" — then pick **local, remote (cloud), or join** | **Workflow 1 — Provision** |
| "join / connect to an existing (remote) archive I'm part of" | **Workflow 1b — Join** |
| create a book, grant read/write, serve, drain the queue, inventory | **Workflow 2 — Operate** |
| "give <channel/book> its own index/media server" (or share one at creation) | the **hosting choice** — offered in **Workflow 2** at creation; the later split-out is in **Workflow 4 — Maintain** |
| run / install / check the custodian SERVICES (processor · listener · intake · intelligence loop · drains), make the pipeline resident, automate request-handling/onboarding, "why didn't a request auto-fulfil / is my automation up" | hand off to **mnem-arann** (the custodian devops app) |
| "run my own mnem on this computer", or an arann deployment (`target:` set): stand it up, "port it to the cloud", "add / remove a cloud presence", "add a node to my chain" | hand off to **mnem-arann** → "Your own mnem" (it stands up the local target and holds the conversation about where it runs; this skill keeps the record) |
| file / retrieve / list a document | hand off to **mnem-archivist-file** (the sub-skill) |
| "save this link / keep this for reference" — externally-sourced material, path NOT yet chosen | hand off to **mnem-archivist** (the INTAKE sub-skill): licence resolved FIRST and enforced at PUBLICATION (a `personal-reference` tier admits any licence and marks the item `non_distributable`; the redistributive tiers keep their floors), base folder + shard, the sharding validation, the `archive_process_report`. **You own the pieces it needs:** registering the book-local `archive_process_report` type (`content.book_local_types.define_local_type`), key delivery, teaching every egress path to honour `non_distributable`, and — because tier isolation is per-BOOK, not per-folder — provisioning a **separate book** for any tier needing cryptographic isolation |
| clone/fork a book into a LOCAL throwaway worktree, stage work off-chain, push back (FF or merge — never a clobber), propose changes to a book you don't custodian (`pull_request`) | hand off to **mnem-kilai** (the local git-over-books worktree; a conflicted/ungranted push files a `pull_request` for the target's request loop to merge, when the push names a request book — mnem-request-loop) |
| "prove the data plane end to end?" (OPTIONAL — writes a probe kuri; provisioning gate is just chain health) | **Workflow 3 — Verify** |
| backups, key custody, health, capacity over time | **Workflow 4 — Maintain** |
| "commission/retire a bucket / VM / IP / key" (create/tear down infra) | **`physical.commission`** — commission = create + file atomically; `decommission` is book-driven (prevent drift, don't detect it) |
| "audit that the book still matches the cloud" (rare, trust-but-verify; before a teardown) | **Footprint reconcile** (`ops/cloud-footprint.py` — a BACKSTOP; the census never scans the cloud) |
| accession a disk (record + QR), copy/migrate a whole mnembook between disks/cloud, fixity check, "is a disk too old / under-replicated?" | **delegate** to **mnem-accession** (the preservation sub-skill) |
| tap a chain onto a disk series (register / open / tap / resume / close a tap HDD, stage blob locations) | **delegate** to **mnem-accession** § Chain tapping disks (`ops/shelf.py`; design `docs/chain-tapping-plan.md`) |
| map a resource to a domain/subdomain, look up/change a URL, spin up a dev subdomain, PROMOTE a mapping to mainnet (freeze it), "what domains do we control / is this URL permanent" | **delegate** to **mnem-domains** — the resource↔URL mapping + product-naming control plane (custodian-rooted, testnet-default/mainnet-immutable, book-recorded) |
| rename/rebrand a product or domain everywhere (change a display name, move a host/URL, rename an internal symbol) | **delegate** to **mnem-rebrand** — decoupling-first (a name/host change is a one-record `product`/`domain_mapping` edit), residual symbols via `ops/rebrand.py` + the assert-no-stragglers gate |
| "retire / shut down <name>" (rare, destructive) | **`mnem-custodian-decommission`** (a custodian's subtree) then **`mnem-sudo-decommission`** (the whole deployment) — confirm hard; leaves a restorable bundle, no chain mutation |
| "bring a decommissioned archive back" | **`mnem-restore`** — restart from the bundle (same genesis hash), re-hydrate + verify content |
| anything chain-side (build, nodes, genesis, sudo) | **delegate** to metarium-chain-operator/deployment |
| "what's happening / where are we in this?" (orientation) | **the Workflow map + Progress panel** (below) — render in chat |

## Workflow map & progress — show the user where they are (render in chat)

The operator should never have to guess which workflow they're in or how far along it is. Two lightweight
Markdown renders, both **inline in the chat** (no side window, no files):

**1. The workflow map.** Render it when the skill is first invoked in a session, whenever routing is
ambiguous ("set up… no wait, is it already up?"), or whenever the user asks what's happening. Mark the
active workflow with `▶`. Keep it verbatim — it's the one mental model of the whole lifecycle:

```
                    ┌────────────────────────────┐
                    │ 0 · Recall & inventory     │  what do I have? is it up?
                    └─────────────┬──────────────┘
        nothing yet               │               deployment exists
      ┌───────────────────────────┼───────────────────────────────┐
      ▼                           ▼                               ▼
┌─────────────────┐     ┌──────────────────┐          ┌──────────────────┐
│ 1 · Provision   │────▶│ 2 · Operate      │◀────────▶│ 4 · Maintain     │
│  (1b · Join)    │     │ books·ACL·serve  │          │ backups·health   │
└─────────────────┘     └────────┬─────────┘          └────────┬─────────┘
                        optional │                        rare │ destructive→restorable
                                 ▼                             ▼
                        ┌──────────────────┐          ┌──────────────────┐
                        │ 3 · Verify       │          │ Decommission     │
                        │ end-to-end probe │          │   ⇄  Restore     │
                        └──────────────────┘          └──────────────────┘
   day-to-day file/retrieve → mnem-archivist-file · intake judgement (licence+path) → mnem-archivist
   local worktrees/forks → mnem-kilai · disks → mnem-accession · chain → metarium-*
```

**2. The progress panel.** At the START of any multi-step workflow (Provision, Join, Maintain sweep,
Verify, a decommission), render the full step list once; then **re-render the whole block at each
milestone** (don't append line-by-line — one clean block the user can re-read). Markers: `✅` done,
`▶️` in progress (with a short live note), `⬜` pending, `❌` failed (stop there, put the fix in words
below the block, re-render after recovery). Example, mid-provision:

```
Provision "family-archive" · local                        [3/6]
  ✅ 1  chain up — block #142, finality advancing
  ✅ 2  content store initialized
  ▶️ 3  index brain — building…
  ⬜ 4  media server on :8066
  ⬜ 5  inventory book + on-chain ACL
  ⬜ 6  registry record + status panel
```

Rules of taste: one screen max; steps are the workflow's real gates (not tool calls); numbers stay
stable across re-renders so "step 3 failed" means the same thing every time. This complements — never
replaces — `OPERATOR_STATUS.md`: the progress panel is the *ephemeral* "what is this session doing right
now"; the status panel is the *durable* "what exists".

## Operator status panel — the transparency surface (keep it fresh)

The operator should never have to guess their address, what's running, or what block they're on. Maintain a
**`OPERATOR_STATUS.md`** dashboard in the deployment's workspace (e.g. `~/.mnem-archivist/<name>/`) that the
operator keeps open in a docs/preview panel. Generate + refresh it with **`ops/operator-status.py`** — it
probes the chain RPC, the service ports, and the registry and renders a graphical Markdown panel showing:
**who you are** (address, principal, roles, balance, key-custody pointer), **the chain** (RPC, best/finalized
block + whether finality is advancing, peers/sync, sudo, node topology, genesis + spec_version), **services**
(each one 🟢up/🔴down/⚪not-deployed — or **`internal`** for a service that's up but bound to a host you can't
socket-probe from here, e.g. a VM-internal cloud index, so it isn't falsely shown down — with its host:port +
notes, incl. outbox pending), the **complete Infrastructure** (see below), **only the books YOU
are related to** (channel · your role · root_kuri · copy count), and an **⚠️ Attention** list of concrete
next steps.

**Scale discipline (important — the refresh must be quick + light on the chain):** the chain may hold
**millions of channels**, so a refresh is **O(1) on the chain, not O(your books)**.
- **Services + the book list + your identity come from the LOCAL inventory record** (the skill maintains it
  as services/books are created; a commit updates a book's cached `root_kuri`/copy-count). Zero chain reads.
- **The chain is read ONLY for light status** — a fixed handful: reachable? best/finalized block (is finality
  advancing?), peers, sudo, your balance, and the `TotalChannels` *counter* (one read, for scale). **Never
  enumerate channels; never per-book reads on a routine refresh.**
- **Service liveness** is a socket probe (no chain). **Risks** come from the inventory's cached copy counts.
- Per-book DETAIL (arikuris, the content tree, exact copies) loads **lazily when a book is opened**. To
  rediscover books from chain truth, `--rescan-books` does the **bounded** membership reverse-index read
  (this address only, capped) — an explicit, on-demand action, not the routine refresh.
- **Infrastructure section — the operator's COMPLETE infrastructure at a glance.** Renders all seven
  inventory folders (principals / addresses / devices / services / locations / storage / credentials) with
  per-folder counts + items, so nothing the operator runs is invisible — plus the **census verdict**:
  whether the inventory is a **complete, consistent account** of what's running (`🟢 accounted`, or
  `🔴 not accounted` with the gaps folded into Attention: live items not catalogued = under-counted,
  dangling edges, mis-filed records). Pass `inventory["infrastructure"] = {"folders": {folder: [yObj,…]},
  "census": report.as_panel_census()}` — the verdict is computed ONCE by `physical.census.census` (Eval 2's
  checker, the single source of truth) and the panel only RENDERS it (stdlib-only, **zero chain reads**).
  Run/refresh the verdict with `ops/inventory-eval.py` (the acceptance eval) or `physical.census` directly.
  > **⚠️ `🟢 accounted` is NOT a footprint check — it never queries the cloud.** The census asserts internal
  > CONSISTENCY + COMPLETENESS **against the live facts you hand it**; it can't see infra you created but
  > forgot to file (a bucket, a reserved IP, a node/TLS/SA key) — a real run showed all of those "accounted"
  > yet absent from the book. To verify the book against the ACTUAL provider footprint, run the **Footprint
  > reconcile** (`ops/cloud-footprint.py`, below) — that is the check that scans the cloud.
- **Custody & Preservation section** (the long-term-storage responsibility-at-a-glance): pass the
  operator's `storage/` records in via `inventory["media"]` and `preservation_alerts(...)` computes four
  inventory-sourced alerts (**zero chain reads**) — **migration-due** (age > the medium's service life),
  **fixity-overdue** (last verify older than the cadence), **under-replicated** (< 2 live copies),
  **offline-only** (a copy exists but none online). Folded into the Attention list; see **mnem-accession**.

```bash
# routine refresh — light: chain status only; services + books from the local inventory record
ops/operator-status.py --name <archive> --mode local|cloud --rpc <ws://…> \
    --inventory ~/.mnem-archivist/<name>/inventory.json --out ~/.mnem-archivist/<name>/OPERATOR_STATUS.md
# --rescan-books  also refresh the book list from the on-chain membership index (bounded, on-demand)
# --demo          render a representative panel with no live chain (preview)
```

**Build the panel input FROM the book — never hand-roll a fixed record set.** Invoke **`ops/build-panel.py
<out.json> [<base.json>]` DIRECTLY** — that CLI already wraps `derive_panel_input` (which reads the book's
ACTUAL contents — `assets_by_folder` + `get_asset` — into the panel's `infrastructure`/`services`/`media`/
`credentials`/`address`/`principal`, passing through registry-only fields like `books`/`nodes`). Do **NOT**
write a per-deployment wrapper that imports/calls `derive_panel_input` yourself, and do **NOT** hand-roll a
script with a hardcoded list of records — runs drifted BOTH ways (a hardcoded list silently omitted new growth
— a cloud node, a 2nd operator's address, an accessioned disk — and a re-wrap just duplicated the CLI). The
tool is complete; call it. When
the panel is *derived*, every record — present and future — lands automatically and the reconcile below is
trivially clean. `derive_panel_input` emits the `{folders, census}` shape `build_infrastructure` reads and
attaches a `physical.census` verdict computed **from the book alone** — so it asserts *consistency* (folder
placement, closed-vocab edges, every edge target resolving) but **not completeness** (a live address/service/
storage with no record): the pure derivation has no live-infra probe, so run `ops/inventory-eval.py` (Eval 2,
which wires the live facts) when you need the under-count check.

**Reconcile panel ↔ on-chain book (on-demand, A3).** The panel is a projection; the inventory BOOK is the
truth. To catch drift (the run's failure: the panel grew but the book didn't), gather the book's actual
contents (`PrincipalBook.assets_by_folder()`) and diff against the panel with
`operator-status.py::reconcile_inventory(panel, book)` — it reports per-folder `only_in_panel` (unfiled/
unanchored growth → fix with `record_growth`) and `only_in_book` (stale panel → refresh). Run it after
growth and in periodic health checks; a non-empty `divergent` is a bug, not cosmetic. (This walks the book,
so it's an explicit check, not part of the O(1) routine refresh.) With `build-panel.py` deriving the input,
`only_in_book`/`only_in_panel` should always be empty unless growth wasn't filed+anchored.

**Commission = create + FILE, atomically — the WAY the book stays accurate (PREVENT drift, don't detect it).**
The book is the FRONT DOOR for commissioning infra and the CHECKLIST for decommissioning it: **no code path
creates or retires a resource without recording it in the SAME operation**, so the book is correct by
construction and drift is a rare out-of-band escape, not the norm. Use **`physical.commission`**:
- **`commission_storage` / `commission_credential`** — run the actual create/mint (the `gcloud`/`gsutil`/keygen,
  passed as `provision=` / `mint=`) AND file the record with its CANONICAL provider id, in one call. You cannot
  obtain the bucket/key without the record; the key bytes never enter it. Pass the custody location
  (`sealed_on`/`stored_on`) so a minted key isn't left PENDING backup (the key-backup gate above).
- **`file_commissioned(manifest)`** — the CROSS-SKILL contract: the chain-deployment skill hands back a manifest
  of the nodes/IPs/node-keys IT commissioned (`[{kind, subtype, id, …}]`) and the archivist files them all
  atomically — so what the chain skill creates and what the book records can't drift apart.
- **`decommission(asset_id, status=…, teardown=…)`** — the mirror: mark the record retired FIRST (intent
  recorded), then run the teardown. Decommission is BOOK-DRIVEN — iterate the records, retire each — so nothing
  is deleted the book doesn't know, and nothing live is left unrecorded.
The canonical provider id is the record's identity (bucket → storage `name`; VM → device `provider_ref`; IP →
service `endpoint`; key → credential `fingerprint`), set at creation — so a live resource and its record can't
diverge by a friendly-only name (`gcs-content` for bucket `acme-content`).

**Footprint reconcile — the rare BACKSTOP audit (trust, but verify).** Because commissioning files by
construction, the book should already match reality; this is the occasional "did anything escape out-of-band?"
check, **NOT the mechanism** — reaching for a cloud lookup to keep the book current would be catching drift
instead of preventing it. **`ops/cloud-footprint.py --provider gcp --project <isolation-project>`** enumerates
the real provider footprint (read-only `list`s, bounded by the isolation project) and diffs it against the book
(`physical.footprint.reconcile_footprint`), flagging **UNFILED** live resources, **stale** records, and
**not-modeled** ones (firewall/DNS — fine). Run it as a periodic Maintain audit and once BEFORE a decommission.
A clean run is the expectation; an UNFILED hit means something was committed WITHOUT the commission helpers —
file it (with its canonical id) and use the helpers next time. **A failed/partial discovery (auth / disabled
API) returns an error, never a reassuring "reconciled"** — it refuses to pass a project it couldn't actually see.

**Refresh it (then show it) after every state change** — finish provisioning, create a book, grant/revoke
access, commit/file, add or remove a node, drain the outbox, decommission. A stale panel is worse than none;
the routine refresh is cheap (a few status reads + local inventory + socket probes).

## Workflow 0 — Recall & inventory (first — UNLESS you're joining)

> **Joining an archive someone else runs? Skip this — go to [Workflow 1b](#workflow-1b).** A new joiner's
> registry is empty; recalling/preflighting it is a dead end. Workflow 0 is for running YOUR OWN deployments.

Recall the registry (which named archives exist). Target the named one, or take the name for a new one.
Then preflight:

```python
from bootstrap.plan import default_config, preflight, missing
cfg = default_config(mode)      # "local" | "cloud"; override fields from the deployment record
status = preflight(cfg, probes) # probes: chain_reachable / storage_present / serving_up / inventory_exists
print(missing(status))          # the to-do, in dependency order: chain, storage, serving, inventory_channel
```

**Then check the operator's AGENT LOOPS and offer to (re)start them.** Read the deployment's agents —
`inventory.list_agents()` — and for each with `run_as_loop: true`, check whether its loop is currently
running (the deployment workspace keeps a small local loop-state marker: which agent loops are active + when
they last ran — loops don't survive a session, so on a fresh invocation they're usually all stopped). For
each `run_as_loop` agent that ISN'T running, **OFFER to start it** (don't auto-start — confirm), naming its
`skill` + `loop_interval` (e.g. *"`chat-triage` (mnem-chat-triage, every 15m) isn't running — start it?"*).
On yes, launch its skill on that cadence (`/loop <interval> …` invoking the agent's `skill`) and update the
marker. This is what makes the agent schema useful: the operator's loops are declared once in the book and
re-offered every invocation. (Surface stopped loops in the status panel's **⚠️ Attention** list too.)

## Workflow 1 — Provision a named archive (persistent)

**FIRST, always present all THREE ways to start an archive — never offer only a subset:**
- **Local** — runs on this machine: a storage directory + a chain you run locally (or anchor on an
  existing one). Sovereign, offline-capable, and a **legitimate way to run a real archive** — start here and
  grow. A single local node has no redundancy, so the archivist *offers* to add a cloud node for durability
  + reach as you operate (see Maintain) — an enhancement, never a prerequisite. **Disk reality:** building
  the chain node compiles the whole Polkadot SDK — budget **~9 GB** of Rust toolchain + crate cache
  (`~/.cargo` + `~/.rustup`) plus **tens of GB** of build artifacts (`target/`), and **~16 GB RAM**. The
  node binary itself is small (~84 MB), but an **archive** node's DB grows unbounded (the live one is ~3 GB
  today). On a laptop that competes with your daily disk fast — for anything past trying it out, prefer a
  **dedicated machine or a cloud node** (you can pre-build the binary once and pull it, rather than building
  on every box).
- **Remote (cloud)** — runs on a cloud **you choose**: a VM + an object store + a sqlite index + a media
  server, anchoring on a chain stood up via the chain skills. Durable, shareable, always-on. **GCP is the
  reference** (turnkey scripts in `metarium-chain-deployment`), but nothing is GCP-locked: the object store
  is an `ObjectStoreClient` Protocol (GCS today; S3 / Azure Blob just implement it), and any other cloud
  provisions the equivalent VM/store/credentials and runs the same node binary — see the chain skill's
  *Cloud provider* note for the cross-cloud mapping.
  > **⚠️ On ANY cloud, stand the chain up in a NEW, dedicated isolation boundary — never the existing/ambient
  > one.** Defaulting to whatever the CLI is pointed at risks landing a validator in existing (possibly
  > production) infrastructure. The boundary is provider-specific — **GCP: a new project · AWS: a new account
  > (≥ a dedicated VPC + scoped IAM) · Azure: a new subscription (≥ a dedicated resource group) · bare VPS: a
  > dedicated box + its own creds** — but the rule is the same on all of them. Delegating cloud chain setup to
  > `metarium-chain-deployment` MUST create a fresh boundary per chain (named from the chain, billing
  > confirmed, CLI config isolated), recorded in the deployment record — reuse an existing one only on the
  > operator's explicit say-so. (Prime directives 6 *one infra set per deployment* + 2 *never disturb live
  > infra*, applied to the cloud account.) **The boundary decision comes BEFORE any cloud command** —
  > preflight/readiness must NOT probe (or enable an API on) whatever project the CLI happens to point at;
  > establish the dedicated project first (chain-deployment's isolation gate, `assets/gcp-isolation-check.sh`,
  > must pass). A run enabled the Compute API on a pre-existing project before the operator stopped it — don't
  > let the active-project be touched at all until the new one is created + set.
- **Join an existing deployment** — you're a participant in an archive someone else runs → **Workflow 1b**
  (no provisioning; just register it + your keys).

For **create** (local or remote): first take the **archive name** (the deployment), then settle its
**chain** — these are TWO separate names. The archive name (`family-archive`) is NOT automatically the chain
name; ask for the chain name on its own. Then stand up only the missing steps, to LAST:

1. **Chain** — the operator's choice, DELEGATED, and **it has its OWN name — ask for it explicitly; never
   default to the archive name.** Either anchor on an **existing chain** the operator runs (use that chain's
   existing name), or stand up a **new chain** — for which you **prompt for the chain's own name/id (always
   ask, never auto-derive). It must be lowercase letters/digits/hyphens, no spaces (`^[a-z][a-z0-9-]*$`);
   sanitize the input to that, show the user the sanitized id + the rule, and confirm** (e.g. archive
   `family-archive` → chain `family-chain`, or reuse an existing chain you run). It becomes the chain
   id + `spec_name`/`impl_name`, so it's permanent. Delegate to `metarium-chain-deployment`, which enforces this.
   **Local-first is fine** — a
   single local node is a legitimate start for a real archive. Durability + availability are something you
   **grow into, not a gate**: a **≥2-validator + ≥1 archive node** (`--pruning archive` → full history)
   topology removes the single-point-of-failure and keeps the chain reachable + finalizing, and the archivist
   *offers* to add a cloud node (archive or a replica) while operating (see Maintain) — surfaced as a backup
   recommendation, not a prerequisite. Record BOTH the archive name AND the (distinct) chain name, the RPC
   url, AND every node + its IP. Never touch another chain's live nodes. **Chain gate:** once it's up,
   the done-check is **block production + finality** — `best#` AND `finalized#` both advancing. That is the
   only chain verification you need; do NOT write test content to confirm it.

   > **Recommend a REAL local node — NEVER an in-process stub/fake chain.** The default for a new local
   > archive is a **real local Metarium node** (the forked solochain, run persistently — `--dev` only for
   > genuinely throwaway experiments). Do **not** recommend, wire, or "get started with" an **in-process /
   > in-memory stub or fake chain** (e.g. the `MetariumFake` that `tests/` + the acceptance eval use) as a
   > deployment — it is a TEST/EVAL fixture, not a setup option. A stub anchors nothing real: kuris, the ACL,
   > and `PrincipalChannelOf` would be fiction, so "the chain is up" would be a lie. Yes, the real node is
   > heavier to build (see the Local disk/RAM note) — that cost is the point; if the operator wants something
   > light to start, that is a real **single local node** (or `--dev`), still never a stub.
2. **Storage** — local: a directory. Cloud: an object-store bucket on your provider (`cloud_store_ref`;
   GCS `gs://<bucket>[/prefix]` is the reference, S3/Blob via the same `ObjectStoreClient` Protocol).
   > **The cloud store is TWO shared buckets per deployment, forever — never per-app, never per-book**
   > (docs/content-plane-simplification.md §3): `gs://<deployment>-content` (private, sealed truth) +
   > `gs://<deployment>-public` (a disposable cleartext serving mirror; `allUsers` = objects.get only,
   > never list). Provision both + the append-only writer role with **`ops/provision-content-plane.sh
   > <project> <deployment> <region>`** — the `mnemContentWriter` custom role is EXACTLY
   > `storage.objects.create + get` (no delete ⇒ names are write-once; no list ⇒ readers tree-walk), and
   > `… grant <app> <sa|->` binds an app runtime's SA to its OWN `<app>/` prefix (one IAM condition per
   > app forever — adding a book never touches IAM). Isolation is CRYPTOGRAPHIC (the per-book seal), not
   > infrastructural — the buckets stay coarse. The custodian is the sole reaper: **`ops/orphan-gc.py`**
   > (reachability-computing, dry-run default, grace window — NEVER a lifecycle age rule) and
   > **`ops/prefix-usage.py`** (per-prefix bytes/objects + `--alert-gib`) are the standing hygiene +
   > cost-watch tools.
3. **Index** — the lookup-path projection + chain-write outbox. It's a **rebuildable local cache** (replay
   it from the chain + content), so it's **sqlite — a file on the node, whether that node is local or a
   cloud VM**; a cloud node runs sqlite exactly like a local one. Run as a process
   (`index.runtime.build_index_app` / uvicorn) on the canonical **:8067**.
   > **THE CHANNEL-ACL TABLE — take the per-request chain query off the broker's hot path** (the loops
   > go-live 500 class; docs/content-plane-simplification.md §5). The index's tier-2 `authorize` can run
   > against a LOCAL, watcher-fed projection of finalized membership state instead of querying the chain
   > per request: set **`INDEX_ACL_FROM_TABLE=1`** on the index AND run the content-node watcher with
   > **`--index-db <this index's db> --store-ref <the content bucket>`** — flip them TOGETHER (the table
   > is FAIL-CLOSED on cursor lag / finality stall / heartbeat age, so an index reading a table nobody
   > maintains denies every brokered request). Gauges: `GET /acl/status`; operator CLI:
   > `ops/index-acl.py status|resync` (resync = authoritative-empty → deterministic re-derivation from
   > finalized head — cold-start and break-glass, never scheduled). Tier-1 runtimes and tier-3 public
   > reads never touch any of this.
   > **MOUNT THE GENERIC INGRESS — remote members can't file requests without it.** The index only serves
   > `POST /books/{book}/ingest` (the R3-signed write surface every remote member uses to file `create_book` /
   > `grant_balance` / any request into a book they're seated on) when **`INDEX_INGEST_SPOOL_DIR` is set** —
   > unset ⇒ the route **404s** and a seated member's ch4 mailbox is dead (defeating the point of seating them).
   > So `ops/content-node-setup.sh` sets it **by default** (`$ROOT/ingest-spool`); pass `INDEX_INGEST_SPOOL_DIR=""`
   > only to deliberately run an ingest-less node. `INDEX_BOOK_CHANNELS` must include each request book's
   > `{book_uuid: channel}` so the edge's actant-gate can authorize the depositor. Verify with a shaped **422**
   > (not 404) on `POST /books/{book}/ingest`. Then the operator **drains** the spool (`ops/ingest.py drain`,
   > which ANCHORS the channel root so drained ⟺ landed) on a schedule alongside the request loop — see mnem-arann.
   > (loops-run gap, 2026-07-06: a member onboarded fine but hit a 404 filing requests because the deploy never
   > set the spool dir.)
   > **THE INDEX MUST BE PUBLICLY REACHABLE TOO, NOT JUST THE MEDIA SERVER — essential infra, not optional.**
   > A cloud deployment's media gateway is routinely given a public TLS vhost (`public-tls.sh …
   > VHOST=mnem-media`), but the index is easy to leave `internal-only` since it "just" backs the media
   > server's own reads. That silently breaks every REMOTE joiner/guest: the media server refuses to serve
   > ANY object — sealed or not — without a short-TTL capability minted by the index's `POST
   > /authorize-request`, and `ops/collect-keys.py --index <url>` (the self-serve tool a guest runs to pull
   > their auto-delivered content key) needs that same public URL. Without it, key delivery can land
   > correctly on-chain (`content.keydelivery` sealed the grant fine) and the guest STILL can't read
   > anything — a "delivered but unreachable" gap that only surfaces when a real remote member tries to
   > collect (mummai-archives hit this literally the first time a joiner tried, 2026-07-08). **Fix: run
   > `public-tls.sh` a SECOND time on the same content node, same pattern, different vhost/port**:
   > `sudo DOMAIN=index.<yourdomain> UPSTREAM=127.0.0.1:8067 VHOST=mnem-index bash public-tls.sh` (+ the
   > matching DNS A record) — do this at content-node provisioning time, not as an afterthought once a
   > joiner is already stuck.
   > **SIGNBLOB (READ) — on a GCS-backed deployment, grant the content node's service account `signBlob` on
   > ITSELF, or `/authorize-request` 500s the first time a remote guest reads.** The index redirects reads to
   > a V4 **signed GCS URL**; on a keyless GCE instance (default compute credentials, no local private key)
   > that signing falls back to the IAM `signBlob` API, which needs `iam.serviceAccounts.signBlob` — i.e. the
   > VM's service account must be **Token Creator on itself**. The local + media read paths never mint a
   > signed URL, so this hides until a real remote joiner hits `/authorize-request` (mummai-archives,
   > 2026-07-08, right after the projection fix — the NEXT layer of the same "first remote guest" onion).
   > `ops/provision-content-node.sh` now grants it automatically on the gcloud path; do it by hand with
   > `gcloud iam service-accounts add-iam-policy-binding <SA> --project <proj> --member serviceAccount:<SA>
   > --role roles/iam.serviceAccountTokenCreator` (the SA is its own member + resource). Verify by minting a
   > signed URL from a fresh process on the VM (`GcsObjectStoreClient(bucket).signed_url(...)`) — IAM
   > propagation is ~30–60s.
   > **DURABLE WRITE — the cloud index SA also needs `objectAdmin`, not just `objectViewer` (do-not-lose-data).**
   > In cloud mode the index also mints signed **PUT**s (`POST /authorize-write`, PR #158) so a remote actant
   > pushes sealed bytes STRAIGHT into the authoritative bucket instead of stranding them on a gateway's local
   > disk. Reads only need `objectViewer` + signBlob (above), so a node provisioned for reads alone will mint a
   > PUT that then **403s at GCS** — the bytes are lost silently (no read check catches it; live 2026-07-08).
   > Grant the index SA `roles/storage.objectAdmin` on the content bucket (the `serviceAccountTokenCreator` on
   > itself is the same signBlob grant above), and after TLS PROVE it with **`ops/verify-durable-write.py`** (a
   > canary mint→PUT→read-back). This is a supervision + post-deploy gate in **mnem-arann** — a green `/healthz` is
   > NOT evidence writes are durable.
   > Tier note: the signed-PUT machinery above is the TIER-2 write path (a remote actant with no bucket
   > creds). A first-class app runtime is cut over to TIER-1 instead — its own prefix-scoped SA
   > (`ops/provision-content-plane.sh grant`, workload identity on Cloud Run via `--service-account`)
   > writes `gs://<deployment>-content/<app>/…` directly with create-preconditioned PUTs; no mint, no
   > gateway, no index in its loop (worked example: `ops/loops-tier1-cutover.md`). Different principals,
   > different scopes: the INDEX SA keeps objectViewer+signBlob(+objectAdmin); an APP SA gets only the
   > `mnemContentWriter` create+get role on its prefix.
4. **Media server** — `mnem-media-server` on the canonical **:8066**. Env: `MS_CAPABILITY_KEY` (shared with
   the index), `MS_STORE_ROOT` (+ optional `MS_LAN_ROOT`, `MS_REMOTE_BASE`), and `MS_DURABLE_ROOT` — where
   pushes are written; **unset, the accept routes refuse (503)**, because on Cloud Run `MS_STORE_ROOT` is RAM.
   On a machine whose store is a local disk set it to the store directory. **Launch both with
   `ops/start-serving.sh`** — it tries the canonical :8067/:8066 FIRST and only auto-dodges to a free port
   if one is already in use (e.g. the propertyBook desktop app is running its own media+index there); it
   reports any dodge. Don't hand-roll the launch.
5. **Inventory books — the two-level authority skeleton (channels 1–4).** Founding does NOT create a single
   operator inventory; it splits the root of trust into **two authorities**, each self-founding its OWN
   inventory + request book (design: `docs/two-level-authority-and-per-book-keys.md`). Mint **two** sr25519
   keys — a **sudo** key (the chain root — the ONLY authority that whitelists scribes + promotes custodians;
   kept OFF-cloud) and a distinct **custodian** key (the channel authority — creates content books + governs
   their ACL) — then found the skeleton with one call:

   > **Build each founding from THIS flow + the latest `bootstrap` code — never by copying a prior
   > deployment's one-shot script** (`ops/found-<name>.py`, e.g. the old `found-mummai.py`). Those are
   > point-in-time artifacts that go stale as the base evolves: a founding today is `found_deployment`
   > (the channel-1–4 skeleton) PLUS the layers added since — the operator's **whoami** (filed at seat,
   > with `projects[]`), the **chat-triage identity** minted alongside sudo, and **correspondence**
   > (post-office/envelope inbox). Read the current `bootstrap.founding` signature + this skill's seat /
   > whoami / correspondence sections and assemble against the LATEST checkout; deploy the latest service
   > code first (don't found against images/code older than the flow you're running).

   ```python
   from bootstrap.founding import found_deployment
   from content.artifact_naming import artifact_name
   # persistence is wired IN at build time — found_deployment REFUSES a stack with empty keyring_paths
   # (the mummai-founding guard): every mint then auto-persists to every path + the vault, at mint time.
   from content.custodian_escrow import custodian_escrow_config
   stack = build_stack(cfg, chain_client=…, keyring=…,
                       keyring_paths=[f"<DEP>/{artifact_name('<archive-name>', 'keyring')}",
                                      "<off-system backup path>"],
                       vault_id=("custodian", "<archive-name>"),    # + ~/mnem/custodian/<archive-name>/…
                       escrow=custodian_escrow_config(<CUSTODIAN key, built from its recovery words>,  # K2
                                                      pq_seed=<its 24 PQ words>,              # born PQ-native:
                                                      pq_native_since=<its marker's instant>))  # from_pq_seed
   f = found_deployment(stack, sudo=<SUDO addr>, custodian=<CUSTODIAN addr>,
                        sudo_signer=<SUDO key>, custodian_signer=<CUSTODIAN key>,
                        committed_at="<ISO-8601>", sudo_fund=<plancks>, custodian_fund=<plancks>)
   # ⛔ RECORD WHERE THE KEYS LIVE in the founding record — an unrecorded location doesn't exist:
   json.dump({"deployment": "<archive-name>", "founded_at": "<ISO-8601>",
              "keyring_locations": f["keyring_locations"], …},
             open("<DEP>/founding.json", "w"), indent=2)
   ```
   **K2 — KEYRING ESCROW IS ON FROM THE FIRST MINT (docs/k2-keyring-escrow-build-plan.md).** A keyring-mode
   stack REFUSES to mint without `escrow=` (`escrow=False` is the named opt-out, for throwaway chains only).
   With it, every key founding mints is sealed under the custodian principal book's own key and filed there on
   chain (sudo's ch1/ch2 keys wait in `stack.escrow_pending` until the custodian's book exists, then land with
   it), and that home key is granted to the custodian's recovery key: for a custodian born post-quantum native
   (its `pq_native` marker) the hybrid key of its separate 24-word PQ seed, sealed v2 (`EscrowConfig.from_pq_seed`;
   without its PQ seed the config is refused, never quietly built from the account words); for any other custodian
   the X25519 key derived from its recovery words (`EscrowConfig.from_signer`, v1 until PQ4). After founding:
   `ops/keyring-escrow.py check` (exit 0), then `stage --secret <chain>-validator-1-session:validator-session-seed:…`
   + `push` to escrow the validator seed (a one-validator chain halts without it), then `ops/recovery-drill.py`
   with the words + `--keyring <the live keyring>` → exit 0 with `compared: true` (a born-native custodian: its
   PQ words on stdin with `--pq-words --custodian <ss58>`, which also fails unless the home grant is v2). If
   `check` ever reports a
   STALE entry (its key differs from your keyring's; no mint replaces an entry), `stage` refuses until you name it with `--supersede <book>`, and
   it refuses even then if the book's sealed content opens with the CHAIN's key (your keyring is the old one). The off-system keyring copy below is still required — it is the fast restore and the
   home key's only off-chain home — but from here it no longer needs a refresh per minted book.

   **⛔ NEVER A GENERIC FILENAME for a key / keyring / credential.** A bare `keyring.json` / `content.key` /
   `join-keys.json` is unlocatable the moment it's moved and collides across deployments — the direct cause of
   keys getting orphaned + lost. EVERY persisted secret/artifact filename MUST encode its full stack —
   **archive name → channel → book → purpose** — via `content.artifact_naming.artifact_name(deployment,
   purpose, channel=…, book_uuid=…, ext=…)` (e.g. `mnem-archives-keyring.json`,
   `mnem-archives-ch15-d76585ea-content-key.hex`). The rule is now ENFORCED at write time:
   `KeyRing.save` / `vault.deposit` raise on a generic name (`require_locatable_name`;
   `MNEM_ALLOW_GENERIC_KEYNAME=1` is the migration-only escape hatch).
   A name that says exactly what it unlocks is how you find a key again; `content.key` says nothing.

   **⛔ PERSIST EVERY MINTED KEY IMMEDIATELY — TO ≥2 PLACES — a lost keyring is unrecoverable (this once cost a
   full chain regenesis; and on 2026-07-08 it silently orphaned an app's books).** `build_stack`'s keyring lives
   **in memory**; pass **`keyring_paths=[<workspace>, <backup>]` (+ `vault_id=(who, deployment)`) at build
   time** so `mint_book_key` auto-persists every mint to every path the moment it happens — `found_deployment`
   now REFUSES a stack without `keyring_paths`, and a manual mint on a pathless stack still needs
   **`stack.save_keyring(<primary>, <backup>)`** in the SAME process (the helper saves to
   every path 0600 AND re-loads each to verify the minted book_uuids persisted with the same bytes). Keys MUST
   live in **at least two locations** (a workspace copy + an off-system backup) so a single lost/corrupt file
   never orphans content; then also record an on-chain custody POINTER with `register_encryption_key` (WHERE the
   key lives, never the bytes — the third leg, not a substitute). Skip the save and the per-book keys vanish on
   exit: `key_for` silently falls back to the keyring **default** (or KeyError), the channels survive on-chain
   but their sealed content is **orphaned + permanently unreadable**, and because `provision_principal` is
   provision-ONCE you cannot cleanly re-found — the only clean fix is a fresh chain. **This is NOT just a
   founding rule — it applies to EVERY mint site:** `found_deployment`, Workflow-2 `create_book`, and the app
   flows (`create_template_app` / `install_app` / `create_app`). `ops/app.py` now auto-saves after
   create/install/setup-template when `MNEM_KEYRING_PATH` (+ `MNEM_KEYRING_BACKUP`) is set — run it in keyring
   mode, never single-key mode, so new app books get DISTINCT persisted keys (the ch5–8 shared-key incident:
   create_app minted ch6/ch8 keys that were never saved → four books resolved to one default key → a joiner
   seeded records nobody could read). Paths use `artifact_name` (never a generic filename, above). Verify by
   reloading + **decrypting a real leaf**, not just "it saved".
   Via two `provision_principal` calls this founds: **ch1** sudo inventory (sudo signs) · **ch2** sudo REQUEST
   book (custodians are its actants; sudo's loop fulfils whitelist/revoke/grant_balance) · **ch3** custodian
   inventory (custodian signs) · **ch4** custodian REQUEST book (its writers are actants; the custodian's loop
   fulfils create_book/grant_balance). The custodian is seated as an actant in sudo's ch2 (sudo signs that one
   add). **On a chain with namespaces (runtime 108) the layout is six channels (NS6):** the custodian first makes
   **ch3 `/system`** and **ch4 `/directory`** (namespace channels, each with its own keyed book, no seats), then
   its inventory (**ch5**) and request book (**ch6**) are created UNDER `/system`; sudo's ch1/ch2 stay at the
   root; `f["namespaces"]` lists the two, and the custodian's ledger records both (`namespace_registration`).
   Without namespaces it is the four channels above, and the custodian's two books are recorded pending
   `/system` (`f["placement"]`) for the namespace sweep. **Each book gets its OWN content key** (the per-book-key model — a keyring, not one
   deployment key), registered as an `encryption_key` custody pointer (NEVER the bytes) in the OWNING authority's
   inventory. Each owner is `add_actant`ed + `set_principal_channel`ed and the request book's `request` yType is
   defined automatically — so no hand-rolled actant-add, and each book is immediately usable.
   **CREATION-TIME BACKUP GATE (do NOT skip).** `found_deployment` registers those keys (four, or six with the
   two namespace books) WITHOUT a custody location, so they land **PENDING** — the return's
   `f["pending_key_backups"]` lists every one, and the panel's
   key-custody alert reads them as *registered, not backed up*. Founding is NOT done until you (1) back the
   **keyring** (every content key it lists) AND the **two sr25519 seeds** (sudo + custodian) up off-system, and (2)
   CONFIRM each: for every content key `register_encryption_key(book_uuid, inventory=…, signer=…, sealed_on=…`
   *(or `stored_on=…)*` — same book_uuid/name, so it overwrites the placeholder in place and flips PENDING →
   backed-up — and record a `seed` credential for each sr25519 key with its location. **Halt and get the
   operator's explicit backup confirmation before continuing** past founding; treat any remaining PENDING key as
   a release-blocker (see the key-custody prime directive).
   **Then seed each authority's inventory right away** (`f["sudo_inventory"]`, `f["custodian_inventory"]`): the
   SUDO inventory records the **validator/node infrastructure sudo runs** (sudo stands up the starting node) +
   the sudo keys; the CUSTODIAN inventory records its keys. (The per-book key registry records of every founding book are
   ALREADY filed by `found_deployment` — don't re-file them; the seeding step adds principals/addresses/devices/
   services + any OTHER credentials.) `ops/bootstrap_inventory.py` seeds ANY inventory book (pass each authority's
   book + signer + its spec) — inventory (what books exist + where their bytes live) AND principals (who may
   act/read). The bookUUID binding is already done by `found_deployment`, so just **anchor each** after seeding.
   Content books come later (Workflow 2), created ON DEMAND by the custodian. **Every provision here is a signed act the operator decided to make** — the
   passed signers authorize exactly what the pallet forces (sudo signs Root gates + funding + its channels; the
   custodian signs its channels; sudo signs the one seating add); nothing is auto-signed beyond that.
   **Provision the governance surface (then HAND OFF the RUNNING to arann).** Founding's job is to stand up
   the governance SURFACE — the request books, the agent records, the intake channel — not to run the daemons.
   Register the **`mnem-request-loop`** skill as an `agent` record for BOTH authorities — one for sudo over ch2
   (`build_agent("sudo-requests", "mnem-request-loop", run_as_loop=True, signs_with=<sudo>,
   reads_channels=[<ch2>])`) and one for the custodian over ch4 (`reads_channels=[<ch4>]`) — so each processes
   its own request book (fulfilling only its tier's `kind`s, never auto-signing). File them with
   `inventory.define_agent_type(...)` then `inventory.file_agent(...)` into each authority's inventory.
   > **PROVISION the public intake channel (chI) — the governance surface for onboarding.** The deployment's
   > ONE public front door is the **`services/intake`** inbox at **`join.<domain>`**: a prospect has no ch4 seat,
   > so their first contact (Packet 1) can't ride the seated path — the intake is the deliberately-public mailbox
   > they deposit into, and its URL is the ONE thing the custodian ever shares out-of-band (the joiner discovers
   > the deployment name + genesis + ss58 from `GET /` and self-serves — Workflow 1b step 1). **What the operator
   > PROVISIONS here is the on-chain surface it rides**: a **dedicated intake channel (chI)** — create the
   > channel, seat the service's own actant key on it, and seal chI's per-book key to the service.
   > **⚠️ INVARIANT (the operator's to state + hold): chI ISOLATES the cloud credential from ch4** — never seal
   > ch4's key to a public inbox; a compromise of the public intake can spam/read an inbound mailbox, never a
   > governance book, and can fulfil nothing. (The no-intake manual handshake stays only as a fallback for a
   > deployment that deliberately runs no public surface.) Design: `docs/onboarding-plan.md`.
   > **CONSENT + LEASH INVARIANTS the operator states (they outlast whoever RUNS the loop).** However the
   > pipeline is later run, these hold and are the operator's to assert: (a) the processor auto-signs a
   > fulfilment ONLY under a matching operator-authored `decision_policy` allow-rule (`match_policy`) — it
   > auto-signs ONLY what a standing rule already authorized and ROUTES everything else to you (directive 1
   > holds, just pre-authorized). (b) The **key seal is never automated**: a book grant **auto-delivers** the
   > content key to the requester's VERIFIED principal (`content.keydelivery`) → `done`, else DEFERS to a queued
   > `seal_task` (`in_progress`) for the human-run `ops/seal-content-key.py`; only `grant_balance` and an
   > auto-delivered grant reach `done` autonomously. The keys never leave the custodian's own custody.
   > **➡️ RUNNING these is mnem-arann's job — hand off once provisioned.** Once the surface exists (request books,
   > agent records, chI), do NOT stand up or make-resident the daemons here. Hand off to **mnem-arann** (the custodian
   > devops app) to install + run them resident (launchd/systemd, reboot-durable): the request PROCESSOR
   > (`services/autoapprover`), the chain-LISTENER (`ops/watch-channels.py`, which watches ch2/ch4/chI via
   > book-driven `watch_subscription` records), the public INTAKE (deploy via `services/intake/ops/
   > deploy-intake.sh` → map `join.<domain>` → `commission_cloudrun(service_kind="gateway", ingress="public")`
   > to record it), the intelligence LOOP, the spool DRAINS, and supervision. **mnem-arann owns the run +
   > supervision** (the resident-install mechanics, the watchlist projection, the `POST /tick` wakes, "why
   > didn't a request auto-fulfil / is my automation up") — see the mnem-arann skill. This skill provisions; mnem-arann
   > runs.
   > **Cloud-authoritative founding.** Build the stack in `mode="cloud"` so content lives in the object store
   > (the index mints signed URLs, the media server 302-redirects; the store never sees plaintext). Founding is
   > otherwise identical — `found_deployment` only calls stack methods, so it works in either mode.
   > **Any pre-two-level (single-key) deployment stays as-is + untouched** — this is future foundings only.
   > **Founding eval — VALIDATE the book before calling the inventory done (Eval 3).** Right after seeding +
   > anchoring, run **`physical.integrity.validate_inventory_book(<book>, external_refs=[…])`** on EACH
   > authority's inventory (`f["sudo_inventory"]` AND `f["custodian_inventory"]`) and assert `.ok` for both.
   > It proves the book is **schema-valid** (every yObj validates against its resolved schema —
   > no stub/hand-rolled record slipped the gate) AND **referentially closed** (every edge to a device /
   > location / address points at a yObj DEFINED IN THE BOOK, not a bare label or a missing reference — the
   > exact failure where a `custody:runsOn`/`spatial:within` names hardware that was never filed). Pass the
   > archived content book(s) a `custody:storedOn` edge legitimately points at as `external_refs`. If it
   > isn't `.ok`, the summary names the offenders — file the missing yObj (or fix the bad record) and re-anchor
   > before moving on. (Same check the acceptance harness runs as Eval 3; `physical.census` is Eval 2.)
   > **ASK the operator for a NAME first, then their principal profile — don't seed a faceless principal.**
   > When establishing ANY new operator/principal, PROMPT for a **simple display name** (e.g. "mnem live
   > operator") — pass it as `build_principal(..., display_name=…)` (`ops/seed-principal.py --name "…"`) so
   > it is the principal yObj's `name` + `label` (NOT the ss58 address / a derived slug). Then the rest of
   > the self-declared profile (like a unix GECOS): **full_name, email, role, organization, contact,
   > timezone** (all optional — take what they give), `build_principal(..., profile={…})`, so
   > `find_principal`/the panel can say WHO. Always ask for the name; a real run seeded a faceless principal
   > because the flow never asked. (Devices auto-fill from `physical.hostinfo.host_facts()`; locations + the
   > source medium you still confirm.)

> **Channel writes need channel-actant membership — not just the global scribe set.** `create_channel`
> (this pallet version) does NOT auto-add the configurator as a channel actant, yet `request_commit_lock` /
> custodian-metadata / arikuri writes check `channel.actants.contains(signer)` → else `CallForbidden`. So
> **right after creating ANY channel, `add_actant(channel_id, <actant>, signer=<configurator>)`** (the
> configurator can add itself). Global scribe membership only lets you create channels / be added — it does
> not grant write to a channel you aren't an actant of.

```python
from bootstrap.stack import build_stack
stack = build_stack(cfg, chain_client=<chain RPC client>, content_key=<key>,
                    object_store_client=<object-store client>)  # cloud: content in the bucket; index = sqlite (cfg.index_db_path)
```

6. **Mint the `chat_triage_agent` — a SEPARATE identity for the archive's analysis agent.** Alongside the
   sudo/operator key, generate a **distinct** sr25519 address for the `chat_triage_agent` (its own principal,
   never the operator's key reused). Then, in this founding operator's inventory: **(a)** record its address —
   `inventory.put_asset(<triage-addr>, build_address(<triage-addr>, key_class="operational",
   name="chat-triage-agent"), signer=…)` then `anchor(...)` (a key the operator controls → `addresses/`,
   legitimately filed here, unlike a foreign operator's); **(b)** grant it READ on the inventory book it
   already created in step 5 — `add_listener(<inventory channel>, <triage-addr>, signer=…)` (just the listener
   — see (d)); **(c)** **hand it the deployment's content key once** (it's the agent's to hold, in its own
   custody — record the pointer in `credentials/`; the key-custody alert tracks it); **(d)** **`stack.triage_agent
   = <triage-addr>`** so EVERY book created from here on (content books in Workflow 2) auto-grants it as a
   listener — you only grant step-5's inventory book by hand because the agent didn't exist when it was made.
   Keep its address in the deployment record. One triage identity per archive (the founder mints it once); the
   PR-proposing loop runs later (see the conversation-archiving directive above).
7. **Stand up the two-tier self-improvement loop — the triage conversation book + the administrator agent**
   (permanent internal infra within the subnet). The `chat_triage_agent` runs the **`mnem-chat-triage`** skill in a loop (read operators'
   conversations → PRs improving THIS operator skill + tooling); a second agent supervises it. Wire it:
   **(a)** **provision the triage agent's PRINCIPAL book — the unified path, same as every address.** The
   triage agent is not special: like any address it gets ONE principal book via `provision_principal`, and its
   analysis-session transcripts live in that book's `conversations/` (no separate "conversation book" fork).
   The book is signed with the **TRIAGE key** (its configurator; operator-signed → `CallForbidden`), and
   `provision_principal` funds + scribes + custodians it first.
   ```python
   stack.triage_agent = <triage-addr>          # set AFTER founding (never during — found_deployment refuses a
                                               # pre-set triage agent) so OTHER books auto-grant it read (step 6d)
   r = stack.provision_principal(<triage-addr>, governs=False, sudo_signer=<SUDO KEY>,
                                 addr_signer=<TRIAGE KEY>, fund_amount=<plancks>)   # its OWN principal book
   ```
   The triage agent's loop files each session into its principal book's `conversations/`:
   `stack.conversation_book(r["inv_book_uuid"], r["inv_cid"]).file_conversation(<sessionUUID>, …,
   signer=<TRIAGE KEY>, committed_at=…, date="<YYYY-MM-DD>")`. (Its own auto-listener grant is skipped — it
   owns the book.)
   > **Optional ACL split** — only if you want the administrator to read the transcripts but NOT the triage
   > agent's own key custody (`credentials/`): give the agent a SEPARATE conversation channel
   > (`stack.create_conversation_book(<triage-addr>, signer=<TRIAGE KEY>)`), file transcripts there, and grant
   > the administrator read on just that channel (edge-discovered from the principal book). Default is the one
   > principal book above — same pattern as the public/private inventory sensitivity split.
   **(b)** **mint the `chat_triage_administrator_agent`** — another **distinct** sr25519 address; record it in
   your inventory (`build_address(<admin-addr>, key_class="operational", name="chat-triage-administrator-agent")`
   + `anchor`) and back up its key (it's another secret — `credentials/` + the custody alert).
   **(c)** **grant the administrator READ on the triage agent's transcripts** — `add_listener(<triage
   channel>, <admin-addr>, signer=<TRIAGE KEY>)` (listener only) + hand it the read key once. That channel is
   the triage agent's **principal book** (its `conversations/` hold the sessions) — or, if you took the optional
   ACL split in (a), the separate conversation channel (so the admin reads transcripts but not the agent's
   `credentials/`). That is the ONLY book it reads. The administrator runs the **`mnem-chat-triage-administrator`**
   skill in a loop (read the triage agent's sessions → improve ONLY `skills/mnem-chat-triage/` + its tools).
   Record the triage channel (cid/uuid) + the admin address in the deployment record. This loop is PERMANENT
   internal infrastructure (it runs entirely within the subnet boundary), not a temporary measure.
   **(d) Register BOTH as `agent` records — the generalized agent schema** (so the operator can auto-offer
   their loops on invocation, below). Once per book: `inventory.define_agent_type(signer=…, committed_at=…)`
   (files the book-local `/ytypes/agent/` type — per-operator + book-local, never a global YIP). Then file one per agent:
   `inventory.file_agent(build_agent("chat-triage", "mnem-chat-triage", run_as_loop=True, loop_interval="15m",
   signs_with=<triage-addr>, reads_channels=[…]), signer=…, committed_at=…)` and the same for
   `build_agent("chat-triage-administrator", "mnem-chat-triage-administrator", run_as_loop=True,
   loop_interval="…", signs_with=<admin-addr>)`. The `agent` schema (`physical/agents.py`) is **general** —
   `run_as_loop` / `loop_interval` / `skill` (an installed name OR an in-book `skill_source`) — so an operator
   can define ANY agent the same way, not just these two. (The address record in `addresses/` is the agent's
   *identity*; the `agent` record in `agents/` is its *behavior* — they link via `identity:signsWith`.)
8. **Code channels — where this chain's released code lives** (`docs/code-distribution-build-plan.md` D1/D5).
   Every chain carries two code projects, `mnem-archivist` and `mnem-reading-room`; their codebooks hold the
   released trees, and the channels differ from chain to chain (nothing hard-codes them).
   **(a)** `new_project` for `mnem-archivist` and for `mnem-reading-room`, each filed by the **releaser** as
   owner (naming its parent `params.namespace`, optional until NS1b and placed under it from NS2a; a new namespace is its own kind, `create_namespace` (target = the new path; params exactly `display`, `sealed`, `admin`; non-delegable, so the custodian approves every one)), each a console approval. The releaser is ONE identity across every chain: seated on this tenant
   chain, the owner of both projects, holding each codebook's content key, with a fee balance, and signing with
   the SAME publisher key it uses on every other chain (addresses compare by public key; ss58 prefixes differ).
   **(b)** The custodian files the two projects in its `deployment_config` `code` —
   `build_deployment_config(…, code={"mnem-archivist": {"project_uuid": "<project-uuid>", "codebook":
   {"uuid": "<codebook-uuid>", "channel": <n>}}, "mnem-reading-room": {…}})`, carrying every other field
   (`genesis`, `rpcs`, the core endpoints, `chain_name`) from `inventory.read_deployment_config()`, because the
   singleton re-file replaces the whole record — then `inventory.file_deployment_config(…)` (it upgrades a book
   holding the 1.0.0 type, which refuses `code`, via `ensure_deployment_config_type` first) — then runs **`ops/propagate-custodian-config.py`** so every
   operator's whoami carries `deployment.code` (their next `ops/refresh-vault.py` lands it in
   `deployment.json`). Where the tenant has an intake, set `INTAKE_CODE` (the same JSON) and `INTAKE_RPC`, and
   redeploy it (`services/intake/ops/deploy-intake.sh` with `CODE=` / `RPC=`): a deploy gate, so it waits for
   the operator's word. Check `GET /info/<deployment>` shows `code` afterwards.
   **(c)** The first release onto this chain, per product. With THIS deployment's operator env exported (one
   deployment per run): `ops/release-code.py push --product <p> --repo <checkout> --deployment <d> --from
   origin/main --data-schema <n> [--requires 'mnem-archivist>=<v>']`. The push also files the release zip's
   kuri as an ARIKURI on the code channel, so the channel must allow ad-hoc arikuris (the `new_project`
   default; check it was not narrowed). Then, with the publisher seat's env: `ops/release-code.py publish
   --product <p> --version <v> --repo <checkout>`, which replaces `latest.json` with this chain's root added
   (the zip is unchanged).

   **As run on mummai (2026-11-04) — what step 8 actually takes:**
   - **The releaser is its own seat.** Mint it with the mnem-operator join flow (`ops/join-request.py` mint →
     off-system backup → a custodian invite from `ops/intake-invite.py` (operator tooling, not part of the public release) → the deposit with `--confirm-backup`
     → the console seat → `--poll` → `ops/register-join.py`). A seat came with a fee balance (1 MAI on mummai).
   - **Every LATER chain seats the SAME key** — never a fresh mint, or the chains disagree on the publisher
     (tenant-a's first releaser was a separate key, `5FnPRyEj…`, which is exactly the drift this avoids):
     `DEP=~/.mnem-archivist/<tenant>-releaser ops/join-request.py --intake-url <the tenant's intake> --invite
     <token> --same-key-as <first-chain>/<releaser-identity>`. It reads the releaser's keys in process from the
     operator vault, checks they hold together, records the same address and enc key as a seat on the new
     archive, and deposits. The source identity must already be backed up off-system (it refuses otherwise);
     there is no second backup gate and no second custody copy. Then `--poll` and `ops/register-join.py` as usual.
   - **The relay may refuse the seat's Packet-2 relay token (401).** That refusal is deterministic: the relay
     re-checks every token's signature against its own master `MNEM_RELAY_TOKEN` and keeps no per-operator
     state, so waiting never clears it. File the two `new_project`s over the public RPC meanwhile:
     `MNEM_RPC=<public rpc> ops/file-request-kilai.py … --no-relay` (the same request, signed locally; the
     chain's ACL still decides). Then fix the cause: compare the toolbox's and the relay's `MNEM_RELAY_TOKEN`,
     and check the relay image vendors `content/relay_tokens.py` (an expired or denylisted token is the
     other cause). On mummai it predates this run (#707).
   - **Reading the codebook coordinates after approval.** The whoami carries only `{project_id, roles}`. The
     books are named by the `/keyring` grant leaves the fulfilment filed in the RELEASER's principal book, at
     `/keyring/<role>/<aa>/<bb>/<project_uuid>/<book>.yobj` (or the legacy flat `/keyring/<book>.yobj`). Walk the
     whole subtree with the index's `GET /books/<principal>/list?folder=…`, one folder per call (gated by the read
     ACL; unsigned only while `require_list_auth` is off); the `<project_uuid>` segment, where present, is a
     cross-check on which pair belongs to which project. Collect each key with
     `ops/collect-keys.py --deployment <d> --identity <releaser> --book <uuid>` (the releaser must hold the
     codebook keys to push). Resolve each channel with the chain's `BookUuidToChannel`. `create_project`
     provisions the code book BEFORE the data book, so the lower channel of a pair is the codebook. Which pair
     belongs to which project is the custodian inventory's to say (its `purpose: code` registration per
     `project_uuid(<project_id>)`), so (b) derives the block from the inventory and checks it.
   - **(b) signs as the CUSTODIAN, a different hand from sudo.** On mummai the Secret Manager names are
     inverted: `custodian-key` is the chain's SUDO key (5EZoMi…), and `mummai-custodian-key` is the CUSTODIAN
     (5GVora…), which signs every inventory write. The inventory is the ch3 book. No custodian-toolbox tool
     files `deployment_config` or re-propagates whoamis yet, so arann's cloud hand cannot do (b) today: it
     is a local custodian run with that env exported, from the CANONICAL checkout (the service venvs live only
     there). Making it a console-approved toolbox action is the open follow-up.

Write the deployment record to the registry. This infra is meant to LAST — keep it running. **Then generate
the operator status panel** (`ops/operator-status.py … --out …/OPERATOR_STATUS.md`) and show it — that's the
operator's first transparent view of what they now have (address, services, block, books).

9. **The directory — every archive has one, from the first seat** (`docs/directory.md`). Run the toolbox's
   `directory_create` (the custodian provisions one data book; idempotent through `existing`) and record its
   coordinates in the deployment's onboarding config — `directory_databook {uuid, channel}`, model left
   unnamed (= identity) while the book is empty. On mnem.com that is `mnem-cloud/ops/set-custodian-directory.py`
   (dry run, then `--apply`), which `ops/tenant-config.py` carries into the console session. **Without it every
   join is refused** (`join_accept` no longer skips the directory silently) unless the deployment says
   `directory_model: "none"` on purpose. An archive provisioned before 2026-11-29: create it, then run
   `backfill_directory` (dry run first) to bring in everyone already seated, check them on the console's
   Identity page, and only then name `directory_model: "identity"` — each step on the custodian's word.

### Domains are a SEPARATE provisioning step — a tenant does NOT get them with the archive

A freshly provisioned tenant can hold books, seat operators and deploy services while EVERY domain route
fails, and it fails in ways that read like bugs in the domains code rather than a tenant that was never
wired for domains. Driven live on mummai 2026-09-14, where `example.org` looked attached in the console and
three routes were down.

**The four things a tenant needs before any domain route works.** Check all four; each is a separate act
and any one missing breaks a different route:

| what | where | check it |
|---|---|---|
| `cloudflare-api-token` secret (Zone→Read, DNS→Edit) | tenant project Secret Manager | `gcloud secrets list --project=<tenant>` |
| `CLOUDFLARE_API_TOKEN_SECRET_NAME` → that secret | `custodian-session` env | `gcloud run services describe custodian-session …` |
| `MNEM_HAND_IDENTITY` = the hand's own SA email | `mnem-toolbox` env | same, on the toolbox |
| `siteverification.googleapis.com` ENABLED | tenant project | `gcloud services list --enabled --project=<tenant>` |

Plus the ownership act, which has TWO shapes depending on who verified the apex first — App Engine checks
whether **the calling identity** owns it, so the hand must end up an owner either way:

  * **An apex nobody has verified**: the hand does it ITSELF and no manual step exists.
    `webResource.insert` makes the AUTHENTICATED CALLER an owner, so a hand that mints its own token,
    writes its own TXT record through the Cloudflare credential above and calls insert ends up an owner in
    one pass. Prefer this — attach apexes through the hand before verifying them by hand.
  * **An apex a HUMAN already verified** (the estate's existing domains): the hand cannot insert, because
    the webResource exists — a `GET` returns **403 "You are not an owner"** rather than 404, and a 404
    would have meant nobody verified it. An existing owner must ADD it, and that add has exactly one
    working route.

**DO NOT SEND ANYONE TO THE SEARCH CONSOLE UI FOR THIS.** Its Users-and-permissions screen resolves GOOGLE
ACCOUNTS only, so a service-account address fails there with **"Failed to add user: email not found"** —
measured on example.org 2026-09-14, after which `verified` stayed `null` and the failure looked like the
apex rather than the UI. The add goes through the Site Verification API, called by an account that is
ALREADY a verified owner (a human's; an ADC token needs `x-goog-user-project` set or the API 403s for a
missing quota project):

```
TOKEN=$(gcloud auth application-default print-access-token)
# 1. read the current owners — the PUT replaces the list, so send it back in full
curl -H "Authorization: Bearer $TOKEN" -H "x-goog-user-project: <tenant>" \
  https://www.googleapis.com/siteVerification/v1/webResource
# 2. PUT the same record with the hand's SA appended to `owners`
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "x-goog-user-project: <tenant>" \
  -H "Content-Type: application/json" \
  -d '{"site":{"type":"INET_DOMAIN","identifier":"<apex>"},"owners":[<existing…>,"<hand-SA>"]}' \
  https://www.googleapis.com/siteVerification/v1/webResource/dns%3A%2F%2F<apex>
```

The resource is `INET_DOMAIN` / `dns://<apex>` — the DOMAIN property. A URL-prefix property
(`https://<apex>/`) is a different webResource and does not satisfy this.

**One more IAM grant the refusal names but is easy to skip:** the hand mints its siteverification-scoped
token by SELF-IMPERSONATION (`iamcredentials.generateAccessToken` on its own SA, authorised by its ambient
`cloud-platform` token, which does not subsume the siteverification scope). So it needs
`roles/iam.serviceAccountTokenCreator` **ON ITSELF**. Without it `verified` is `null` with
`Permission 'iam.serviceAccounts.getAccessToken' denied`; `missing_grants` prints the exact command.

**Read the `undetermined_reason` — it changes as you fix things, and that is the progress bar.**
`getAccessToken denied` → the IAM grant is missing. `You are not an owner of this site` → IAM is fine and
the ownership act is what remains. Treating both as "verification is broken" hides which half is done.

**Diff against a tenant that works.** `example-tenant-project` has the secret and the enabled API; comparing the
two projects found every gap in minutes and is faster than reading the refusals one at a time.

**A custodian-held apex is per-TENANT, and the model holds N of them as peers.** There is no primary and no
secondary: `held_domain` carries no ranking field and no default-apex marker, `held_domains()` is a set, and
`expose_service` takes `apex` as a REQUIRED parameter it never derives. So "add another domain" is another
`attach_apex`, and the only thing a second apex needs that the first did not is a caller that names it.

### Operator SERVICE DEPLOYS are a separate provisioning step too — and need their own identity

A tenant that can seat operators, hold books and answer correspondence still cannot deploy a service for
one. Driven live on mummai 2026-09-14, where an operator's `deploy_service` ask was refused FIVE times in
a row, each time by a different layer, each time truthfully.

**The one provisioning act, because `deploy_service` refuses the default Compute SA by design** ("a missing
`--service-account` runs it as the broad default Compute SA — a privilege footgun, so we refuse rather than
silently drop the flag"):

| what | why it is its own thing |
|---|---|
| a RUNTIME service account for operator services | never the tasks invoker / `tenant-provisioner`: that one deploys, reads secrets and impersonates itself, so an operator's service inheriting it would hold every capability the estate has |
| `roles/iam.serviceAccountUser` on it, for the deployer | the deploying SA must be allowed to ACT AS the runtime one, or gcloud refuses |
| `CHAIN_DEPLOY_SA` on custodian-session | unset REFUSES, deliberately — falling back to whichever SA is around is how a service quietly comes up over-privileged, and nothing downstream notices because it works |

```
gcloud iam service-accounts create svc-runtime --project=<tenant> \
  --display-name="Operator service runtime"
gcloud iam service-accounts add-iam-policy-binding svc-runtime@<tenant>.iam.gserviceaccount.com \
  --member="serviceAccount:<deployer-sa>" --role="roles/iam.serviceAccountUser" --project=<tenant>
gcloud run services update custodian-session --project=<tenant> --region=<region> \
  --update-env-vars=CHAIN_DEPLOY_SA=svc-runtime@<tenant>.iam.gserviceaccount.com
```

### THE CLOUDFLARE CREDENTIAL IS NEEDED IN **TWO** SERVICES, for two different reasons

Wiring it into `custodian-session` and calling domains done is the trap — it was mine, hours apart, on the
same tenant. The console READS domains (`/v1/domains`, the DNS-records reconcile) and the toolbox WRITES
them (`link_domain` / `expose_service` fulfilment is a hand act, not a console act). Each resolves the
credential from its OWN env, and each fails in its own dialect:

| service | needs | failure when missing |
|---|---|---|
| `custodian-session` | `CLOUDFLARE_API_TOKEN_SECRET_NAME` | **502** on every domains route (`CloudflareUnavailable` is a `CfError`) |
| `mnem-toolbox` | `CLOUDFLARE_API_TOKEN_SECRET_NAME` **and** `CLOUDFLARE_ZONE_ID` | **501** `expose_service driver unavailable: set the Cloudflare zone id` |

The toolbox needs the ZONE ID too, and nothing else does — `DeployConfig.from_env` reads
`CLOUDFLARE_ZONE_ID`, while the console resolves its zone per-apex from the held-domain record. A console
that answers domains questions perfectly is no evidence the toolbox can write a CNAME.

### A DEPLOYED SERVICE IS PRIVATE, and a CNAME is not a route

Two separate facts, and neither is what the deploy lane does:

  * **Cloud Run requires IAM auth unless told otherwise.** A freshly deployed service answers **403** to
    the public; `gcloud run services add-iam-policy-binding <svc> --member=allUsers --role=roles/run.invoker`
    is what makes it reachable, and it is deliberately NOT part of filing a deploy — an operator asking for
    a service to run has not asked for it to be public.
  * **A proxied CNAME to the run.app host does not make Cloud Run serve that host.** DNS resolves, the
    request reaches Google, and Cloud Run answers its own branded 404 because it routes by Host header and
    has no mapping for the custom one. Measured: `starter-app.example.org` → Google 404 while the run.app
    URL served the app's own `{"detail":"Not Found"}` from FastAPI. Telling those two 404s apart is the
    whole diagnosis — a Google-branded error page means the host never reached your app.

    The remedy is a Cloud Run domain mapping or a Cloudflare Origin Rule rewriting the Host; the mechanics
    and the region gotchas live in **`mnem-arann`**.

### The deploy lane has FIVE seams, and each reports only its own missing input

This is the shape worth carrying, not the specific fixes. A request kind crosses five layers, and **every
layer can be internally correct while the one above it discards what the one below needs** — so the error
you read names the layer that noticed, never the layer that dropped it.

```
room files kind  →  DETERMINISTIC_KINDS (may Approve decide it alone?)
                 →  PERFORMERS           (can anything execute it?)
                 →  approve_request_params (what gets RECORDED on the action)
                 →  the params mapper      (what the hand is CALLED with)
                 →  the tool               (what it refuses)
```

Measured, in order, on one ask: *not on the deterministic approve path* (no performer) → *missing
'service' and 'project'* (mapper) → *needs an image ref or a source dir* (the approval had discarded
`code_book` two layers up) → *needs a service_account* (nothing provisioned it).

**The diagnostic rule: read a refusal as naming the layer that NOTICED.** If a tool says an input is
missing, ask what was supposed to supply it, then what was supposed to record it, then what was supposed to
allow it — upward, one seam at a time. Three of those four were invisible to a full green suite in every
repo, because each repo's tests assert one side of a seam nothing asserts across.

**A fileable kind is not a performable one.** `DETERMINISTIC_KINDS` and `PERFORMERS` are different lists
answering different questions, and a kind absent from BOTH passes the invariant that holds them together —
vacuously. That is exactly how `deploy_service` reached an operator's inbox with nothing able to carry it
out.

**A ChainAction is idempotent on its dedup key, so fixing the recorder does NOT heal a recorded action.**
An action recorded before a fix keeps its params forever; re-approving re-DRIVES it rather than re-records
it, and it fails identically. The remedy is a NEW ask (a re-ask is a new question, never an edit of a
settled one) — which is why every filing having its own uuid matters operationally, not just
philosophically.

**A freshly anchored request 404s on approve for up to ~20s** — the console's window read is TTL-cached.
That is not a lost filing; re-read before concluding anything.

## Workflow 1b — Join an existing deployment (the JOINER's side)

You were invited to an archive someone else runs. You **provision nothing** — joining is a **two-package
handshake**: you hand the host ONE package, they hand you ONE back, you register it. Don't recall the
registry, don't preflight, don't stand anything up. Just three steps:

**1 — Obtain the custodian's PUBLIC INBOX URL, ready your package (Packet 1), and deposit it.** The one
thing the custodian shares out-of-band is their **public intake URL** (the onboarding front door —
`services/intake`, docs/onboarding-plan.md); everything else is discovered from it.
```bash
# a) discover + mint — the deposit is WITHHELD behind a backup gate. GET / on the inbox returns the
#    deployment name (it lands in your SIGNED claim from the SOURCE, not typed), the genesis hash (your
#    verify-the-chain anchor), and the ss58 format:
DEP=~/.mnem-archivist/<name>  ops/join-request.py --intake-url https://<their inbox> [--full-name … --role …]
# b) back the keys up off-system (the mint prints where: the vault identity's keys/join-keys.json), THEN
#    release — the packet is self-SIGNED + POSTed to the inbox
#    (you get a poll token scoped to YOUR packet):
DEP=~/.mnem-archivist/<name>  ops/join-request.py --intake-url https://<their inbox> --confirm-backup "<where>"
# c) their pipeline (intake → chain → listener → processor → loop) answers; collect Packet 2 (the genesis is
#    cross-checked against discovery — a mismatch hard-stops):
DEP=~/.mnem-archivist/<name>  ops/join-request.py --poll
#   run it with a venv that has the live extra, e.g. services/bootstrap/.venv/bin/python ops/join-request.py …
# NO-INTAKE FALLBACK (a deployment without a public inbox): the manual two-package handshake — run without
# --intake-url (--name <archive> required); the released MARKDOWN package is what you hand the operator by
# any channel, and their side is "Granting a SECOND operator", below.
```
It mints YOUR identity — a fresh **sr25519 address** (your on-chain identity) + an **X25519 enc_key** (so
the host can seal the content key to you) — stores the secrets in the operator vault identity's
`keys/join-keys.json` (0600; the workspace keeps only `seat.json`) and the key-custody copy. **CREATION-TIME
BACKUP GATE:** the seed signs as you and the enc-private decrypts the content key, so both are unrecoverable if
lost — the mint step therefore does NOT print the shareable package. It prints a blocking demand instead; only
after you back up those keys off-system and run `--confirm-backup "<where>"` (which records a custody ack —
a location + non-secret fingerprint, never the secret — next to the keys) does it release the **package**. Then
hand that package to the operator who runs the archive. **That is everything they need** — their side is
"Granting a SECOND operator", below. (No node, no chainspec on your end if they give you a hosted RPC.)

**ALWAYS ask where the backup goes — never assume, and never work around a refused mint.** Two things
about this step are easy to get backwards, and both bite later:

**`--name` is the ARCHIVE's name, not a label for this identity.** With `--intake-url` it is *discovered*
and overwritten from the inbox (`args.name = disco["deployment"]`), and `discover()` hard-aborts if the inbox
doesn't front a name you passed. The vault path is `(who="joiner", deployment=<archive>)`, so a
SECOND mint for the same archive is **refused outright** — and the abort's own hint ("pick a different
`--name`") is *misleading in the discovery flow*, because the inbox won't front a different name.
A genuine second identity for one archive needs a distinct vault **`who`** (`content/vault.py`:
"use a distinct `who` (e.g. `who='joiner/<name>'`)"), which `ops/join-request.py` hardcodes and does not
expose. So if you truly need a second identity for an archive, that is a **tool gap to raise** — do NOT
invent a name to get around the refusal, and do NOT delete or move the vaulted identity to "unblock" a
mint until you know whose it is.

**Enumeration already exists — use it instead of hand-listing.** `ops/vault.py list`
(`content.vault.list_vault`) prints every key file under the vault root, and `ops/verify-backup.py` diffs
that set against the newest snapshot manifest as a backup-COMPLETENESS gate. `--confirm-backup "<where>"`
already records the location per identity — an append-only custody ack (`backed_up_at`, kinds, a
non-secret fingerprint) in the deployment workspace's `key-backup-acks.json`. What is genuinely missing is
only the JOIN of the two: the acks are per-`DEP`, so "which identities exist, and is each one backed up
off-system" still needs the vault list read alongside each workspace's acks. That is what the first-class
local key index will close (the `identities[]` roster of §3 + the `mnem keys backup` bundle of §5,
`docs/design/local-key-identity-workspace.md` — designed, not built).

So the standing rules:
- **Ask, don't infer, before you pass the gate.** Ask the user explicitly where this identity is backed up
  off-system, and pass only what they actually said to `--confirm-backup`. Never pass the vault path — the
  vault (`<$MNEM_VAULT|~/mnem>/joiner/<archive>/`) is the CANONICAL SECRET HOME, same machine and same
  disk, so recording it as the backup makes the custody ack true about a location and false about
  survivability, which is the one thing the gate exists to prevent.
- **Once the user tells you a backup has happened (e.g. "I've plugged in the USB, back it up now"),
  perform the actual copy immediately and completely — don't re-ask for that specific action.** That
  instruction is itself the user's standing authorization for the copy; asking again each time defeats the
  point of them saying it once.

**2 — Receive the host's package (Packet 2) and register it — ONE COMMAND: `ops/register-join.py`.**
After `ops/join-request.py --poll` saves `join-response.json`, run `DEP=~/.mnem-archivist/<name>
ops/register-join.py` — it does the whole joiner step-2 idempotently: (a) `set_principal_channel(<principal
channel>)` (your one self-keyed act; skips if already set); (b) unwraps the Packet-2 `keyring` INLINE
bootstrap keys (`content.keygrants.unwrap_join_keyring`) → a locatable keyring; (c) reads your
`/whoami.yobj` and VERIFIES the custodian `(request_book, index_url)` pair resolves; (d) records the
deployment. It also writes the OPERATOR VAULT (`$MNEM_OPERATOR_VAULT`, default `~/.mnem-vault`) — the
identity plane the rest of the ops tooling binds to — whenever the identity resolves there, which it does
after a `join-request.py` mint: the keyring lands in that identity's `keys/content-keyring.json`, the
endpoints in the deployment's `deployment.json`, the principal-book coords in its `identity.json`. Use
`--deployment <name> [--identity <who>]` instead of `DEP=` to act purely from the vault — or
`--intake-url <intake>` and leave `--deployment` out: the archive's name is then READ from the intake. The name
is always the intake's (it names the vault folder and every `https://<name>.local/…` permalink): a typed
`--deployment` that disagrees with the intake (the flag, or the deposit receipt `join-request.py` saved) or
with Packet 2's `deployment` REFUSES before anything is signed, naming both. Without
`--identity` the tools run as the machine's ACTIVE identity for that deployment
(`<vault>/deployments/<name>/active-identity.json`, the file the Reading Room's switcher also writes; see
it with `ops/identity.py show <name>` and switch it with `ops/identity.py use <name> <who>`). On an archive
where you hold TWO identities and none is active, the vault-bound tools REFUSE to guess and print the
list: name one, or choose the machine's identity. Then you can file requests immediately over **kilai+relay** (`ops/file-request-kilai.py`, the
node-less primary path — needs your `relay_token` + request-book key from Packet 2; the legacy
`ops/file-request.py` ingress lane is 404 on a stateless/App-Engine index — see "How you WRITE from here"
below). Do NOT hand-run the steps below unless the tool can't (they are what it wraps).
**⚠️ Private-RPC join → set_principal_channel over the RELAY needs the per-operator `relay_token`.** The join
RPC is almost always a private `ws://10.x` the remote joiner can't reach, so `register-join.py` lands
`set_principal_channel` over the keyless chain-**relay** — node-less, via `mnembook.relay_client.RelayMnembook`'s
token-carrying PREPARE path (the relay composes + reserves the nonce, the joiner sr25519-signs the returned
payload, the relay submits; keys never leave). The relay is **bearer-gated in prod**, so this REQUIRES the
joiner's per-operator `relay_token` — it rides in Packet 2 (the `join-response`'s `relay_token`), and
`register-join.py` picks it up automatically; override with `--relay-token` / `$MNEM_RELAY_TOKEN`. Without a
token every relay call **401s** (the classic "join accepted but stuck at register" symptom). The relay base
defaults to the join-response's `relay_url`; override with `--relayer` / `$MNEM_RELAYER`. (`--sign-rpc` is
deprecated + ignored — the prepare path sources metadata/nonce from the relay itself.) This REPLACED the old
opaque `mnembook.transport.submit_extrinsic` path, which sent NO token and used a stale `extrinsic_hex` field
the live relay rejects. Per-operator tokens are minted at seat time (see the whoami/relay-token flow) and
revoked via the relay's `MNEM_RELAY_DENY`.
**⚠️ The bootstrap principal-book key rides INLINE in Packet 2, NOT an on-chain grants leaf** —
`ops/collect-keys.py` (which reads `/keyring/<book>.yobj`) reports "no grants leaf" for it; collect-keys is
for SUBSEQUENT auto-delivered grants only. **The keyring entry's `sha256` is the checksum of the WRAPPED
blob (delivery integrity), NOT the hash of the plaintext key** — hashing the unwrapped key gives a different
digest; that is not a wrong-key alarm (`unwrap_join_keyring` verifies the right thing).

The mechanics the tool automates (the host's Packet 2 carries): the
**hosted-infra surface** — chain **RPC url** (hosted node), the **public media gateway URL** (you fetch
sealed content there), and the host-side **index** (lookup + read authorization) — **you spin up NONE of it,
and you are not EXPECTED to: infra is a CUSTODIAN responsibility. No node, no media server, no index; your
whole client footprint is your keys + their endpoints** —
confirmation of your on-chain **grants** (actant/listener on the books you can access), the channel of your
**OWN principal book** (the host custodian CREATED + CONFIGURES it — every book under a custodian is theirs
to create; you are actant + listener on it), a per-book **content KEYRING** (one sealed key per book you can
access, each with its sha256 — NOT one deployment key), and the `chat_triage_agent` address.
Verify you're on the right chain (`chain_getBlockHash(0)` == the packet's genesis), then for EACH keyring
entry sha256-check + unseal it with your enc-private from step 1 — through the canonical read path
(`content.keygrants`), which applies the per-book context `mnem-content-key:<bookUUID>` each key was sealed
with — and load it into your local keyring (keyed by bookUUID). Then write the **deployment record** to the
registry: NAME, `chain` (RPC), `media_server` endpoint,
your principal channel, the book→channel bindings you can access, and your keys (your identity + the per-book
keyring). **Then your two FIRST ACTS — self-keyed, only YOUR key can sign them (Packet 2 names them):**
(a) `set_principal_channel(<your principal channel>)` — points `PrincipalChannelOf[you]` at the book the host
created (the pallet self-keys this pointer, which is why the host couldn't finish it); (b) seed your principal
yObj into that book — it arrives empty and you are its actant. **ASK for a simple NAME and pass it as
`ops/seed-principal.py --name "<e.g. mnem live operator>"`** (→ the principal yObj's `name`/`label`), along
with the self-declared profile.

**3 — Verify reach + hand off.** Read a channel you were granted + hit the media-server permalink (the
listener gate must admit you). If you'll create your OWN books, set `stack.triage_agent` (consent first — see
the triage-agent note). Then day-to-day file/retrieve is **mnem-archivist-file**. (If a grant is missing,
ask the host — being added as actant/listener is THEIR job, not yours.)

**How you WRITE from here (no infra):** your actant seat in the host's **request book** is your mailbox up.
The PRIMARY write path is **kilai+relay** (node-less; needs your `relay_token` + the request-book key, both
from Packet 2): `ops/file-request-kilai.py --book <request-book> --channel <request_channel> --kind
create_book --target "<label>"` with `MNEM_RELAY_URL`/`MNEM_RELAY_TOKEN`/`MNEM_CLOUD_STORE_REF`/
`MNEM_INDEX_URL`/`MNEM_OPERATOR_MNEMONIC`/`MNEM_CONTENT_KEY_HEX` set — content crosses the media gateway, the
anchor rides the relay, keys never leave (the host's request loop fulfils — `mnem-request-loop`). The legacy
generic ingress (`ops/file-request.py` → `POST /books/{book}/ingest`) is the keyless-sender lane and is **not
mounted on every index** (a stateless / App-Engine `default` index returns 404 BY DESIGN — it can't host the
spool+drain; don't try to "fix" it with `INDEX_INGEST_SPOOL_DIR`). Use the ingress only where a resident-drain
node mounts it; as a seated operator, prefer kilai+relay. (Ingress-only lanes that CAN'T use kilai — no chain
seat — are API-participant deposits + offline device uploads; see `mnem-correspondence`/`mnem-post-office`.)

> **After you file, POLL — and if it stalls, NUDGE THE HOST (don't wait forever).** Fulfilment is the
> CUSTODIAN's loop, not yours — a filed request only lands when the host's processor runs (auto-fulfil kinds
> like `create_book`/`grant_read` in seconds when the loop is up; human-approved kinds like
> `publish_application` when an operator is present). So after filing, poll the request's status —
> `ops/services.py mine --requester <your ss58>` (status + any attached `result` endpoint), or re-read the
> request book — until it flips `pending → done`/`rejected`. **If it's still `pending` after ~30 min with no
> movement, ALERT the operator to follow up with the HOST out-of-band** (the loop may be down, the kind may
> need a human who isn't present, or a service deploy may be sitting for approval — a stuck `pending` is not
> a "keep polling silently" state). Poll on a sane cadence (not a tight loop); surface the nudge with the
> request uuid + kind + how long it's been pending so the operator can chase the right custodian.

> **Your `whoami` is where the correspondence config lives — read it, never guess it.** Your principal book
> carries a typed **`/whoami.yobj`** leaf (yettagam `whoami` 1.0.0, YIP-0021; PUBLIC, so you read it with no
> content key): your address + enc public, your principal book, **your custodian's address + principal book
> + `request_book` + `request_channel` + `index_url`** (the correspondence config — the triple whose loss
> strands you), **the deployment endpoints — `index` (content_index), `media`, and the chain-`relay_url`
> (the chain-relayer — see the submit note below)** (+ backup
> `rpcs`), and the `app_id`s you hold roles on. **This is how you START operating and how you register/file:
> read `deployment.{content_index,media,relay_url}` + `custodian.{index_url,request_book,request_channel}`
> from your own `/whoami.yobj` and go.** A later
> session that is unsure how to reach the custodian READS the whoami — it never re-derives the request book.
>
> **PREPARE + SIGN LOCALLY, use the relayer ONLY to submit — you never need the node RPC.** To register
> (`set_principal_channel`) or file a chain extrinsic, you do NOT need a reachable node RPC — the deployment's
> node RPC is typically a private `ws://10.x` you can't route to, and that is FINE, not a blocker. The
> **chain-relay_url is the intended submit transport, not a fallback**: `POST /chain/prepare {module,call,address}`
> → the relay builds the extrinsic payload server-side (it holds the metadata) → **SIGN that payload LOCALLY
> with your key** (the seed NEVER leaves the machine) → `POST /chain/submit-prepared` with the signature. (Or
> `GET /chain/signing-context` + build+sign locally + `POST /chain/submit`.) So: prepare + sign locally,
> relayer submits — no RPC hang, no metadata on your side. The relay is authenticated — it needs a **relay
> token** (a pre-shared credential from the custodian; if you don't have it, ask via a plain-text
> correspondence, below). `mnembook.transport.submit_extrinsic` implements the RPC-or-relayer selection; the
> relayer paths are `/chain/{prepare,submit-prepared,signing-context,submit}`.
>
> **⛔ Do NOT probe/guess cloud hostnames (GCP Cloud Run / App Engine URLs) to find the index/media/relayer —
> that is BREAK-GLASS ONLY.** The endpoints live in your whoami (and the deployment record); read them there.
> Guessing hostnames wastes time and misleads (a Cloud Run 404 is ambiguous; the index is often App Engine,
> not a `mnem-index-server-*` Cloud Run). Break-glass (probing infra directly) is a last resort for a genuine
> recovery when the book truly can't be read — not the first move. *(Learned 2026-07-23: reached for it too
> early instead of reading the whoami / the control-plane deployment env, which had `MNEM_INDEX_URL` all along.)*
>
> **If you hit an issue you can't resolve from your book — ASK THE CUSTODIAN IN PLAIN TEXT.** Your actant seat
> in the custodian's **request book is your mailbox up**: file a plain-text **correspondence** to the custodian
> (a human-readable ask — "I can't reach X / my whoami is missing Y / what's the relay token", via
> `ops/file-request.py` / the correspondence lane, `mnem-correspondence`/`mnem-post-office`) rather than
> guessing infra or break-glass probing. The custodian answers into your mailbox. Plain-text correspondence to
> the custodian is the FIRST recovery move when blocked, not the last.
> The trap that has burned operators: the request book is the **custodian's** book and is NOT any book in
> your `join-response.json` (guessing from there 403s every filing — hit live 2026-07-14). The same index
> MAY serve both your content books and the request book — **the probe, not an assumption, decides**:
> `GET <index_url>/books/<request_book>/root_kuri` must return a real root, not `unknown book`. If your
> whoami is absent (older seat), that absence is the bug: ask the custodian (out-of-band if the request lane
> itself is broken) to run `ops/seed-whoami.py` — don't limp along on join-response guesses.
>
> **Route the request-book coords through a SINGLE seam.** The seat (actant + listener on the request book),
> the sealed per-book request-book key, and the advertised `whoami` correspondence pair must ALL read ONE
> source of the `(request_book, request_channel)` coordinates — never three hand-copied literals that drift.
> A member seated on their own principal book but NOT on the custodian's request book is a tier-0 stranger who
> can file nothing up (the "seated-but-mute" failure: seat without seal, or no seat at all). One seam also
> makes **per-operator (individual) request books** — one request book per member instead of one shared
> custodian request book — a simple future SWITCH (repoint the seam) rather than a rewrite across the seat,
> the seal, and the whoami.

### Granting a SECOND operator access (the host's side)

When another **person** joins an archive you run (vs. adding more of your OWN nodes), the grant lives
**ON-CHAIN** — do **NOT** record the foreign operator in your inventory. Your inventory is *your own
infrastructure* (keys/devices/services YOU run); a foreign party is not that, and their `address` is a key
**they** control (the `addresses/` folder is own-keys-only — filing theirs there falsely claims you control
it). Their identity is hosted in **their own principal book** — a channel **you create + configure** for them
(the custodian-creates rule) but whose content THEY author and whose `PrincipalChannelOf` pointer only THEY
can set (self-keyed) — not in your inventory.

> **Accepting is GATED on having the joiner's package — receive it FIRST.** You cannot start accepting until
> the joiner has sent you their Packet 1. The accept tool enforces this: `ops/join-accept.py` run without a
> `--packet` prints *"RECEIVE THE JOINER'S PACKAGE FIRST"* and stops. So step one of accepting is literally:
> get their package, then run `ops/join-accept.py --packet <their-package.md> --rpc <hosted-wss-rpc> --genesis
> 0x… --media <https media URL> --books <chan,…> [--tier reader|writer] [--inventory-channel <joiner inv>]
> [--promote-custodian] [--triage-agent 5…]`. It **does NOT seal any key** — it prints the **two-level** grant checklist (Level 1
> sudo whitelist, Level 2 custodian ACL + provision the joiner's inventory) and emits the Packet-2 skeleton
> with a per-book **keyring** you fill by running `ops/seal-content-key.py` yourself (below). It **guards the
> `--media` URL** (rejects placeholder / loopback / non-TLS — a joiner runs no node and fetches over the
> gateway, so it must be a real public https endpoint).

**Two packets, no back-and-forth** (a real join dripped requests — fund now, retrieval-unblock later, …; don't):
- **Packet 1 (new → host):** the joiner's package — their **sr25519 address** + **X25519 enc_key** (+ an
  optional principal profile), produced by `ops/join-request.py` (Workflow 1b step 1). That is everything the
  host needs. (You feed it to `ops/join-accept.py`, above.)
- **Packet 2 (host → new) — ONE self-contained TEXT doc, no binary transfers.** Binaries don't survive
  casual transfer (a run lost the chainspec + the sealed-key file; only the markdown arrived). So: each granted
  book's sealed key goes **inline as base64** in a per-book **keyring** (each ≈92 B, with its sha256 to verify);
  the **chainspec isn't needed at all** when you give a hosted RPC (below). The doc **also carries the
  `chat_triage_agent`'s address** (so the joiner sets `stack.triage_agent` and their books auto-grant it read —
  part of the shared-infra model, all within the subnet boundary; the joiner still consents). The doc carries:
  the **HOSTED-INFRA surface, stated explicitly** — chain node (RPC), media gateway, AND the host-side index —
  so the joiner KNOWS they spin up **no node, no media server, no index**, and that they are **not EXPECTED
  to: infra is a CUSTODIAN responsibility** — only custodians run infrastructure; members are pure clients
  (a joiner who isn't told will stand up their own media/index for nothing; their whole client footprint is
  their keys + your endpoints), the
  grants, the joiner's **own principal channel + their two self-keyed first acts**, the per-book **keyring**,
  and the triage-agent address — everything reconstructable from text. The joiner is then read+write AND able
  to run their own tasks, with nothing left to ask for.
- **Hosted RPC (so they run no node + need no chainspec):** expose the node's RPC over TLS on its own
  hostname (`public-tls.sh`), but FIRST restart the node with **`--rpc-methods safe`** — otherwise dangerous
  methods (`author_rotateKeys`, …) are exposed; safe-mode allows only reads + signed-extrinsic submission
  (the chain ACL still gates every write). They verify they're on the right chain with
  `chain_getBlockHash(0)` == the packet's genesis. (Exposing the SOLE authority's RPC is fine at small
  scale; a dedicated non-authority RPC node is the cleaner split if load grows.)

The host's batch is **two-level** (one approval; dry-compose all first, directive 3a). The rule that shapes
it: **every book under a custodian is CREATED and CONFIGURED by the custodian — anyone else is only ever an
actant (write) or listener (read) on it.** A joiner cannot create ANY channel: `channel_added` requires the
signer to be in **both** the scribe set and the custodian set, and a joiner is scribe-only (custodian-set
membership is a deliberate promotion, never a join tier):
1. **LEVEL 1 — SUDO (off-cloud, Root):** whitelist them into the **scribe set**
   (`force_add_node_to_scribe_set(<new addr>)`) — the participation gate every actant/listener must pass; add
   the **custodian set** (`…custodian_set`) ONLY if you're promoting them to create their OWN channels
   (`--promote-custodian`; default joiner = scribe only). **PRE-FUND them — via a TRANSFER, not a mint:**
   `balances.transfer_keep_alive(<new addr>, <small, e.g. 1–10 MAI>)` (moves existing MAI, issuance unchanged)
   — NOT `sudo forceSetBalance` (that MINTS; reserve it for genesis). A 0-balance account can't submit ANY
   extrinsic, so fund as part of onboarding.
2. **LEVEL 2 — CUSTODIAN (every call signed by YOUR custodian key):**
   - **Create the joiner's principal book YOURSELF** — `stack.create_book(<custodian addr>,
     signer=<custodian>)` + `mint_book_key(...)`; you are its custodian AND configurator, per the rule above.
     Do **NOT** reach for `provision_principal` / `grant_on_book`'s auto-provision branch here — that path
     signs `create_principal_book` with **`addr_signer` (the joiner's own key), which a REMOTE joiner never
     sends you** (Packet 1 is address + enc_key only; a run stalled exactly here). It exists for LOCAL
     principals whose keys you hold (your own agents; an operator standing up their own subnet). Then seat
     the joiner on their book: `add_actant(<inv chan>, <joiner>)` + `add_listener(<inv chan>, <joiner>)` —
     they write/read their own identity record; they do not govern the channel.
   - **Two self-keyed acts stay the JOINER's** — put them in Packet 2 as their **first acts** (the pallet
     forces it, you cannot do them): (a) **`set_principal_channel(<inv chan>)`** — the `PrincipalChannelOf`
     pointer only THEIR key can set (the guard is just that the channel exists), so until they sign it
     `find_principal` cannot resolve them; (b) **seeding their principal yObj** — the book arrives EMPTY and
     they author their own profile (they're actant on it).
   - **Tier ACL on each shared book:** **reader → `add_listener`**; **writer → `add_actant` +
     `add_listener`**.
   - **Seat them as an actant of your request book** (`add_actant(<your req chan>, <joiner>)`). This is NOT
     an over-grant — it is the joiner's ONLY mailbox UP: `grant_balance` (they WILL run out of MAI) and
     `create_book` (new books are custodian-created, so a member ASKS and your request loop fulfils). This
     ACL **is** the authoritative permission record — don't duplicate it in your inventory; "who can access
     my book?" is read from the channel's actant/listener sets. **The request-book seat is write-ACL only —
     not sufficient by itself:** a request is *sealed* content, so the joiner ALSO needs your request book's
     per-book key (step 3). Seat without seal ⇒ "file requests up" silently fails.
   - (Once the joiner has set their pointer, LATER grants can use `stack.grant_on_book(...)` — its provision
     branch skips when `PrincipalChannelOf` is already set, and its ACL seating is idempotent.)
3. **Seal each granted book's key to their X25519 `enc_key` — a HUMAN step, per book, via
   `ops/seal-content-key.py`.** The agent NEVER seals a real key in-process (a read-secret-then-encrypt-to-a-
   stranger shape). Per-book keys → you seal each granted book's OWN key (a keyring, not one deployment key):
   **their principal book** (from step 2 — pass `ops/join-accept.py --inventory-channel <it>`), each shared
   book, and your request book. `ops/join-accept.py` emits the exact `seal-content-key.py` command per book —
   run it yourself, paste each entry into Packet 2's keyring. **If you seated the joiner in your request book,
   pass `ops/join-accept.py --request-book <that channel>` so the seal step ALSO emits your request book's key
   — without that key the joiner has write-ACL but can neither seal a request nor read the `request` type to
   validate one, so the federation-ladder promotion path is dead for them.** NEVER in the clear (the chain key
   never transports it; the read boundary stays a separate gate, directive 4).
   - **REQUIRED — ALSO seal the joiner their OWN principal-book content key.** When you create the joiner's
     principal book (step 2) and deliver keys, seal them the key of THAT book too:
     `keygrants.add_grant(empty_grants(<joiner-principal-book-uuid>), <that book's content key>, <joiner
     enc_public>)` (context `mnem-content-key:<joiner-principal-book-uuid>`), delivered inline like the other
     sealed keys. **Why:** onboarding otherwise seals the joiner the CUSTODIAN's book keys, never their own
     principal book's — so anything the custodian later delivers INTO their principal book (keyring content-key
     grants AND `stream_capability` capability grants) is filed encrypted with that book's key and is
     UNREADABLE to them (confirmed live 2026-07-06: the capability delivery couldn't be read until the joiner
     got their principal-book key). Sealing it at join makes all principal-book delivery work for guests.

> **Federation ladder — the tiers you grant, and promotion.** A joiner is a per-book **reader** by default
> (`--tier` defaults to `reader` = listener, least privilege); pass **`--tier writer`** to grant write
> (actant+listener) — an explicit opt-in, never the silent default. Two higher tiers are DELIBERATE promotions
> of an existing member, all on the SAME chain (**"a subnet, not a separate network"** — a separate chain is
> out of scope):
> - **Custodian** — a remote member is **scribe-only** (their principal book was custodian-created; they never
>   entered the custodian set at join), so promotion is
>   **`stack.promote_to_governor(<addr>, addr_signer=…, committed_at=…, sudo_signer=…)`** — pass `sudo_signer`
>   so it adds the custodian-SET membership (sudo, off-cloud), and it requires their `PrincipalChannelOf`
>   pointer set (their Packet-2 first act). It MATERIALIZES their **request book** (created only on promotion —
>   never an empty one). Note `promote_to_governor` signs with `addr_signer` — the member's OWN key — so a
>   REMOTE promotion is executed by THEM (you supply the sudo half; the two-level split again). They can now
>   create + govern their OWN channels and grant ACLs on them independently of you; **owning a request book —
>   not set membership — is what signals a governor.** They then run their own request-processing loop over that book — register the
>   **`mnem-request-loop`** skill as their `agent` record (`reads_channels=[<their request-book channel>]`).
> - **Validator** — delegate to the chain skill's *add-validator* so they run their own node in the validator
>   set. Custodian + validator = **infrastructure independence WITHIN your chain** (own node, own channels, own
>   ACLs; same genesis, same sudo root).

**What it takes for them to actually READ sealed content — the FULL requirement, three gates, ALL needed:**
(i) **listener ∈ the channel's on-chain set** (granted in step 2); (ii) **the content key** (step 3);
(iii) **a reachable authorizer that checks (i) and yields a per-kuri capability the gateway serves.** Reads
are **self-service — no per-read round-trip, no host secret**: the joiner discovers what to fetch by walking
the channel's anchored root (the bookUUID is `uuid5(genesis:channel)` — derivable, never handed over).
**R3 is SHIPPED as an INDEX endpoint** (the clean design — the gateway is UNCHANGED; it already serves
index-minted capabilities): `POST /authorize-request {token, delegation}` verifies the device-signed request
+ the chain-key delegation (`content.reqauth`) + the on-chain listener set, then mints a capability **for the
requested kuri**. Being **kuri-based** it covers the **two-hop media** read — the sealed blob at a leaf's
`source.ypath` (a *kuri*, no logical path) that the **path-based `/authorize` could never mint for** (it only
reaches the 3 KB leaf yObj — confirmed end-to-end — plus `/authorize` trusts an unauthenticated `principal`).
So the cross-operator client: walk the root → for each kuri (leaf yObj AND its `source.ypath` blob) sign a
request → `/authorize-request` → capability → GET the gateway → unseal. **Works on the next install** (the
index ships the endpoint; the runtime wires the sr25519 verifier — `_sr25519_verifier()`, **cross-check once
against a real signed delegation** before relying on it). The stale-ws `/authorize` 500 after a node restart
is also fixed (the reconnecting `connect()` wrapper). The host-minted per-blob capability bundle remains the
manual stopgap on an OLD deployment that predates the endpoint.

**Their own inventory book** (if they create one): **first GET EXPLICIT CONSENT to the triage agent, THEN
`stack.triage_agent = <triage-addr>`** (the address from packet 2). Setting it means **the host's analysis
agent can read all of this operator's books — every conversation transcript AND content change.** It all stays
WITHIN the subnet boundary (op-1's chain + governance, no cross-network hop), so it's part of the shared-infra
model — but it's still a visibility choice, so **the joining operator says yes to it knowingly** — surface it
as its own decision (`AskUserQuestion`-style), in plain terms: *"The archive runs a `chat_triage_agent` that
reads your conversations + book changes to improve the tooling — part of the shared-infra model, all within
this chain. Grant it read on your books?"* If they decline, leave `stack.triage_agent` unset (their books
simply aren't granted — everything else still works; you can grant it later). It is a knowing shared-infra
choice, NOT a temporary beta concession — the triage loop + conversation-saving are permanent. Then **`stack.create_principal_book(operator, signer=…)`** —
which wires BOTH on-chain mappings in one call (bookUUID↔channel via `set_book_uuid` AND address→inventory via
`set_principal_channel`), so neither is forgotten (a run set only the address link), **and auto-grants the
`chat_triage_agent` as a listener** (because `triage_agent` is set) so the analysis agent sees this operator's
`conversations/` + book changes too — no extra step to forget. Likewise every content book they create. Seed +
anchor with `bootstrap_inventory(…, committed_at=…)`. The triage agent is the *host's* key, so **don't file it
in their own `addresses/`** (foreign key → on-chain listener only, the purity rule); it decrypts with the
deployment content key they were already handed (no separate key for it). Nothing about them goes in YOUR
inventory. **Removal** is the
inverse + inventory-free: revoke actant/listener on-chain (and `removeValidator` if they were one), rotate
the per-book read key if sensitive. Nothing to un-file, because nothing was filed.

### Seat-time records — whoami + operator_seat (do these AS PART of seating, not later)

Seating a member is not done until two records exist:
1. **Their `whoami`** — run **`ops/seed-whoami.py --operator <ss58>`** after their principal is filed. It
   resolves every field FROM CHAIN + your inventory (their principal channel/book + enc key from their
   principal; your address/principal book; your request book + channel + the index that serves it from your
   book registrations/deployment config; declared roles from your `app_role` records; the archive's NAME from
   `--deployment-name`, else the vault-bound `MNEM_DEPLOYMENT` that `ops/as-custodian.py` sets, else the
   deployment_config's `name` — a `--deployment-name` disagreeing with the bound name refuses, the
   `"deployment"` placeholder refuses, and `chain_name` (the chain project's id) is never used) and files the typed
   leaf PUBLIC at `/whoami.yobj` in THEIR principal book. Packet 2 should still STATE the correspondence
   config in text, but the whoami is the durable, self-serve copy their future sessions read.
2. **Your `operator_seat` record** — the member registry row in YOUR book at
   `members/active/<aa>/<bb>/<uuid>.yobj` (`/ytypes/operator_seat/`: address, tier, principal channel,
   seated_at). `stack.grant_on_book`/provision file it; if you seated by hand, file it by hand. This is what
   makes a custodian-config change broadcastable (see "Custodian-field changes", below) — the chain's
   `PrincipalChannelOf` map is the exhaustiveness cross-check, the registry is the durable enumeration.
   Counting members = counting `members/active/` leaves (never a stored counter).

### App roles — the policy plane (who may do what on an app)

An app is SEVERAL purpose-classified books (`book_registration.purpose: code|data` — loops: ch15+ch17 code,
ch16 data). Access to it is a ROLE SET per operator, recorded as `/ytypes/app_role/` records in YOUR book
(`app_roles/active/<aa>/<bb>/<uuid>.yobj`; revoke MOVES the leaf to `app_roles/revoked/…` — folder-state,
counts by subtree) and projected into each operator's whoami. Two planes:

| role | plane | enforcement |
|---|---|---|
| `code-viewer` / `data-viewer` | access | listener seat + that class's book keys sealed to their enc_key |
| `data-editor` | access | actant seat + data-book keys (an app's RUNTIME identity = exactly this) |
| `committer` | access+workflow | actant on code books → direct kilai push to origin |
| `code-editor` | workflow | edits their local clone; files `pull_request` on a conflicted/contended push. NOTE: a genuinely seatless (non-actant) push RAISES `CallForbidden` and files nothing — that lane needs `stage_contribution`, unwired as of PR D |
| `reviewer` | workflow | approves/rejects `pull_request`s (needs code read) |
| `deployer` | workflow | may file `deploy` for the app (ship the anchored head) — orthogonal to code read |
| `editor` | access | actant seat on BOTH classes' books + both classes' keys — full authorship, no ownership |
| `owner` | all | the full set |

Composition expands at CHECK time, never in records: `owner` ⇒ all; `committer` ⇒ `code-editor` ⇒
`code-viewer`; `reviewer` ⇒ `code-viewer`; **NO implicit cross-class read** (`code-*` never implies
`data-*` or vice versa — grant explicitly). **`ops/assign-app-role.py --app-id <a> --operator <ss58>
--roles <r,r>` is the ONLY mutation path**: it writes/supersedes the policy record, re-projects the
operator's whoami, and PRINTS the reconciliation checklist (the exact `add_actant`/`add_listener` seats per
purpose class + the per-book `ops/seal-content-key.py` command for every sealed book a role can now read
— **key sealing stays a HUMAN step, always**). The request loop consults these records to route + gate
(`mnem-request-loop` §"Role gate + relay routing").

### Write model — seats authorize, keys decrypt (why operators route writes through you)

Two independent layers, and confusing them causes phantom "auth" bugs:
- **Chain seats** (actant = write, listener = read) are AUTHORIZATION — who may act on a channel.
- **The book content key** is CRYPTOGRAPHY — who can seal/unseal leaf bytes. The custodian mints + holds it;
  an operator is typically seated WITHOUT it.
So a seated operator CAN write **PUBLIC** leaves (the `public=True` path never touches the content key —
`archiver.archive`: `data if public else seal(...)`) and CAN read leaves sealed **to their enc_key**
(correspondence, key grants, relay), but CANNOT seal/unseal book-keyed content. That is why their supported
write surface is the REQUEST LANE (file on your request book; you fulfil with the key) and why answers are
DELIVERED into their book sealed to their enc_key. A 403 on the request lane is almost never this — it is
usually a wrong-book address (see the whoami note above).

### Custody doctrine — rotate operators, back up the custodian

The blast-radius asymmetry is deliberate and the recovery procedures differ in KIND:
- **Operator addresses are DISPENSABLE — rotate, never recover.** Identity continuity lives in the
  PRINCIPAL (a rotation co-signs the same `principal_id` with the successor address), not the address.
  Lost operator keys are not an incident, they're a ceremony: **`ops/rotate-operator.py --old <ss58>
  --new-packet <join-packet>`** retires the old `operator_seat` (moves it to `members/rotated/` with
  `rotated_to`), re-keys their `app_role` records, re-files their principal with the new proof, re-projects
  their whoami, and PRINTS the human steps. **The first is to cut the old address off** (the console's Machines
  page: the address, "Retire this machine"; or the `revoke_access` tool), best before the script runs: the script changes records only, the seats are on the chain, and until they are
  taken off the old key still opens what it could open. The others: a `revoke_address` request via the sudo lane
  (`force_remove_scribe`: it can write to no channel any more, but it keeps its seats and with them its reading), and the new address's whitelist/`set_principal_channel`/seats/re-seals). **A rotated address is NEVER
  reinstated** — `file_operator_seat` refuses it by code, with no override.
- **Custodian keys are the CATASTROPHIC asset** — the book content keys are the only decrypt path (ch14 is
  the standing proof of a lost mint). Prevention is the VERIFIED backup: the nightly `ops/backup-secrets.sh`
  must include the vault, and **a key that isn't in a verified backup doesn't exist** —
  `ops/verify-backup.py` (the completeness gate: live keyring × chain books × vault listing × the OPERATOR
  vault's `identities/*/keys/` — `$MNEM_OPERATOR_VAULT`, a separate tree from `$MNEM_VAULT` — diffed against
  the newest backup manifest) must be green before any ceremony that mints keys. **Read MISSING and STALE as
  different diagnoses:** MISSING means the snapshot never held that file, STALE means it holds older bytes.
  The gate will not answer one with the other, so a same-named key under a `.retired-*` / `.superseded-*`
  sibling can never stand in for a live one — which is why `--allow-stale` is safe as a pre-rotation check
  and unsafe as a habit.

### Custodian-field changes propagate — or operators strand

Any change to what operator whoamis record about YOU (`custodian.*`: your address, request book, index_url;
`deployment.*`: rpc/media/content_index endpoints) is **NOT DONE** until
**`ops/propagate-custodian-config.py`** has re-projected every operator's whoami (it enumerates from the
`members/active/` registry, cross-checks the chain's `PrincipalChannelOf` snapshot, and reports any diff).
For a DOMAIN cutover follow `docs/endpoint-cutover-runbook.md`: publish the new `channel_config` binding →
propagate whoamis → verify each operator re-resolves → grace window with the OLD domains still answering
(421s) → retire. **Never retire the RPC and all old content endpoints in the same window** — the chain is
the recovery root operators fall back to.

> **ONE WRITER PER BOOK PER WINDOW — interleaved ops-script anchors LOSE LEAVES (hit live 2026-07-14).**
> Every ops script builds its OWN stack with its OWN local projection; `anchor()` advances the chain root to
> *that process's* tree. Interleaving writes to the same book from several processes (or from a process
> whose projection db is stale) means a later anchor from an older base ORPHANS the leaves the other writer
> just anchored — the rollout that seeded the member registry + app roles lost all 7 records this way to a
> subsequent anchor from a stale-projection process, silently (every writer printed success). The guards:
> (1) batch a book's writes in ONE process (one loaded base, serial anchors); (2) point ad-hoc/ops runs at a
> FRESH scratch `MNEM_INDEX_DB` so the stack re-projects from the live anchored root, never a stale cache;
> (3) after a multi-record ceremony, RE-VERIFY from a second fresh process (`list_*` off the new root) —
> in-process reads always look right, only a fresh load proves the chain has it; (4) while the resident
> drain/processor is anchoring a book, don't anchor it ad-hoc from a second stack.

## Workflow 2 — Operate (the ongoing job)

- **Books + ACLs:** `stack.create_channel(...)` then **`add_actant`** (write — including the creator itself;
  `create_channel` does NOT auto-actant the configurator) and `add_listener` (read) — the book↔channel
  binding + the on-chain actant/listener sets ARE the access control.
  **Offer the hosting choice at creation.** A custodian's channels don't have to share one server: the
  DEFAULT for a new book is to join the deployment's existing index + media server (zero extra cost — say
  so), but the custodian operator may instead want a **dedicated index+media pair for this channel** (its
  own ports/VM — `ops/start-serving.sh` locally, `ops/provision-content-node.sh` on a VM). Present both,
  default to sharing, and note the decision is **reversible later** — a shared channel can be split out to
  its own servers whenever the operator asks (see Maintain), because the chain is the authority both
  rebuild from.
  > **CANONICAL INVARIANT — ONE master index per channel; cloud-hosted ⇒ the CLOUD is master — RESCOPED
  > to the tier model (docs/content-plane-simplification.md §4, 2026-07-09).** Whichever hosting a channel
  > gets, it has exactly ONE authoritative index. Record it per channel; a custodian's local index is at
  > most a read-through cache, NEVER a second master; two divergent indexes for one channel is the root of
  > the joiner-read failure class — all unchanged. What changed is WHO must transit it: the index is the
  > **tier-2 broker** (credential-less members' `/authorize-request`//`/authorize-write`, now backed by the
  > watcher-fed channel-ACL table, fail-closed) plus the master projections — it is **not in the loop of a
  > tier-1 writer** (an app runtime with a prefix-scoped SA, or your own tooling in cloud-store mode):
  > their BYTES go direct to `gs://<deployment>-content/…` and their anchors CAS the chain over any RPC.
  > The master index learns tier-1 writes via the content-node WATCHER (`ops/watch-channels.py
  > --index-db … --store-ref …` — the anchor-triggered path→kuri refresh), not by the writer routing
  > through the broker. Truth lives on chain (roots) + bucket (bytes); the index holds no truth and is
  > rebuildable from both (see the mnem-arann skill / memory `one-master-index-per-channel`).
  > **⚠️ HIGH-RISK: EVERY manual custodian-side write from an operator laptop MUST write-through to the master
  > index — or it silently strands remote guests.** The deployment's own services (the drain, the
  > autoapprover, the resident loop under arann) already push projections. But when you run an ad-hoc admin
  > write from YOUR machine — join admission (`create_book` + seats), key delivery (`content.keydelivery`),
  > `ops/file-principal.py`, any hand-built `Stack` — the write lands in the object store + on-chain but the
  > path→kuri **projection never reaches the master index** unless the stack is wired for it. The bytes and
  > the chain root are correct, yet `index.<domain>`'s `GET /books/{book}/list` returns empty, so the guest's
  > `ops/collect-keys.py` reports "no grants leaf" and can't read/file anything — a "delivered but
  > unresolvable" gap that only surfaces when a real remote member tries (mummai-archives, first joiner,
  > 2026-07-08: ch1–5 projections were ALL empty on the master index because founding + the manual admission
  > ran through pusher-less stacks). **Two rules:**
  > 1. **Wire the pusher into any custodian-side stack:** set `MNEM_SHARED_INDEX_URL=https://index.<domain>`
  >    and pass `build_stack(..., index_pusher=pusher_from_env(chain_sign=<signer>.sign, address=<signer>.ss58_address))`
  >    (`content.index_sync.pusher_from_env`). The projection push is actant-gated on the TARGET channel, so
  >    sign with a key that is an actant of that channel (sudo for the sudo channels 1/2, the custodian for
  >    3/4 and the member books it configures) — a wrong-authority push 403s and keeps only the local write.
  > 2. **Backfill / break-glass when it already diverged:** `MNEM_OPERATOR_MNEMONIC=… ops/sync-index-projection.py push
  >    --index https://index.<domain> --book-uuid <uuid> --channel <n>` (compute-walks the sealed tree, needs
  >    that book's key; pushes over the same actant-gated endpoint) — run it per affected channel. Verify with
  >    `GET /books/{book}/root_kuri` (matches the on-chain root) AND a `list` at a real leaf-parent folder
  >    (root_kuri alone landing is not proof the paths resolve).
  > 3. **The self-healing backstop (once the content-node watcher runs `--index-db --store-ref`):** every
  >    ANCHOR — including a pusher-less laptop write's — triggers the watcher's O(delta) path→kuri refresh
  >    server-side, so the projection heals within ~a block of the root change. The pusher (rule 1) remains
  >    the immediate, belt-and-braces path; rule 3 is what makes a forgotten pusher a latency bug instead of
  >    a stranded guest.
  > 4. **Scope the watcher CUSTODIAN-WIDE, and VERIFY completeness.** The invariant: EVERY channel whose
  >    on-chain `Channels[cid].custodian` is one of YOURS must be watched + projected-on-change by ≥1 index —
  >    NOT "every channel on the chain" (wrong on a shared multi-custodian chain) and NOT a hand-curated
  >    subset (that's how a book silently drops out of the index and its app degrades to a full chain rebuild
  >    per read). Run the watcher with a `--custodian <ss58>` flag for EACH identity the deployment owns
  >    (e.g. the custodian AND the sudo): `ops/watch-channels.py --index-db … --store-ref … --custodian
  >    <custodian-ss58> --custodian <sudo-ss58>`. The scope reads the custodian field per channel on-chain,
  >    so a NEW channel/app-book created under one of those identities is auto-covered — zero per-app wiring,
  >    "impossible to forget." The catch: the existing integrity alarm (`GET /integrity/status`) only fires on
  >    refresh FAILURES, so it CANNOT see a channel that's simply out of the watcher's scope (no refresh is
  >    ever attempted → no failure). The proactive gap-catcher is the completeness cross-check — run it after
  >    provisioning a new channel and on a cron: **`ops/verify-index-completeness.py --index https://index.<domain>
  >    --rpc <ws> --custodian <ss58> [--custodian <ss58> …]`** (public reads only, no keys; exits non-zero on
  >    any custodian channel whose on-chain ANCHORED root isn't projected/fresh in the index). Two gotchas it
  >    encodes: (a) the index projects the channel's ANCHORED root (`channel_state_finalized(cid)["root"]`),
  >    NOT the latest `commit_kuri` (which runs ahead between checkpoints under Minimal policy) — compare
  >    against the anchored root; (b) an EMPTY channel (no anchored root) legitimately 404s "unknown book" —
  >    that's "nothing committed yet," not a gap. **loops 2026-07-13:** the reported "index unknown-book → 10-20s
  >    reads" looked like a projection gap but was a WRONG-UUID (the app resolved `fe2782de`=ch11, an empty
  >    channel, instead of its real data book `7f5632f0`=ch16, which was projected + fresh all along) —
  >    completeness held; verify by (identity, channel, uuid), and repoint the app, before touching the index.
- **Write:** sync `stack.commit(...)` anchors on-chain inline; lazy `stack.commit(..., async_chain=True)`
  enqueues to the outbox, drained by `stack.drain_chain_writes(channel_id, signer=)` on a worker/cron.
- **Drain the ingest spool (the OTHER standing drain):** remote members/devices write publish-first —
  their R3-signed envelopes (`POST /books/{book}/ingest` on the index, actant-gated) sit in the SPOOL
  until `ops/ingest.py drain --book-uuid … --channel … --spool <dir>` files them (per-envelope filer:
  `default`/`timeline`/`request` — `docs/generic-ingress-plan.md`). Schedule it like the chain drain —
  a deployment that accepts remote writes but never drains is silently ignoring its members. Wiring is
  the index runtime's: `IndexConfig.timeline_spool_dir` (the spool; opt-in) + `INDEX_BOOK_CHANNELS`
  (the book↔channel bindings the actant gate checks) — set BOTH when provisioning the index.
- **Serve:** the media server resolves `:8066/<book>/objects/<path>` → index authorizes → sealed bytes
  or a 302 redirect; the permalink is stable across backends.
- **Principals + physical inventory:** the principal registry + the inventory channel (assets as sealed
  yObjs; QR labels via `physical.labels`).
- **Filing a specific document** is the **mnem-archivist-file** sub-skill — hand off to it.
- **The services & applications WINDOW:** the custodian sees their whole cloud-run fleet with `ops/services.py fleet` (from the inventory's `cloudrun/` records — status/tier/owner/endpoints; the footprint reconcile is its honesty check); an individual operator sees + controls what THEY initiated with `ops/services.py mine --requester <ss58>` over the request book (their requests' status + attached `result` endpoints) and stops with `ops/services.py stop --target <provider_ref>` — control is always a REQUEST the custodian's loop fulfils, never direct Cloud Run access.
- **After any of the above, refresh the operator status panel** (`ops/operator-status.py …`) and show it, so
  the operator sees the new book / grant / block / copy-count immediately.

## Workflow 3 — Verify (OPTIONAL data-plane check — NOT the provisioning gate)

**Provisioning is "done" when the chain is healthy (block production + finality advancing) and the stack
processes are up** — you do not write content to prove it. This is a *separate, optional* end-to-end
data-plane proof, run only if the operator explicitly asks: file a small probe object → retrieve it by path
→ hit its `:8066` permalink → confirm the bytes round-trip + the listener gate holds. It **writes a probe
kuri to a channel** (real chain state), so skip it if you'd rather not put test content on the chain.
(Operational confidence, not the full dev acceptance suite — that's in `ops/`.)

## Workflow 4 — Maintain (keep a permanent archive healthy)

- **Health:** periodically re-run Workflow 0; ensure the index + media-server processes + the chain-write
  drain worker are up; watch that the on-chain root tracks the latest commits.
- **Footprint reconcile (periodic BACKSTOP):** keeping the book current is the commission helpers' job (file
  as you create — above), NOT this. On a cadence, run `ops/cloud-footprint.py --project <isolation-project>`
  as a *trust-but-verify* audit that the by-construction invariant held. A clean run is expected; an UNFILED
  hit means something was committed out-of-band (not via the commission helpers) — file it (with its canonical
  id) and use the helpers next time. Don't rely on this to keep the book accurate; rely on commissioning.
- **Reboot survival (set up once, per node):** so the archive comes back after a reboot/crash without the
  operator relaunching by hand — **cloud/Linux node:** `ops/content-node-setup.sh` (run by
  `ops/provision-content-node.sh`) installs systemd units for index + media. **Local macOS archive:**
  `ops/install-reboot-units.sh` installs per-user launchd agents (RunAtLoad + KeepAlive) for the index +
  media server (same `INDEX_*`/`MS_*` env). The units carry the ARCHIVE name — `com.mnem.archivist.<name>.index`
  / `.media`, taken from `$ROOT`'s basename — so several archives on one Mac get distinct, identifiable
  agents (`launchctl list | grep com.mnem.archivist` shows them all) instead of clobbering one shared label.
  The CHAIN node's auto-start belongs to `metarium-chain-deployment`, not here.
- **Stuck commit-thread lock (rare recovery):** a write takes the channel's commit-thread lock, arranges
  the tree, then releases it on the metadata update — and the normal path **best-effort releases on any
  failure**, so a wedged lock only happens if an actant's process **died** mid-commit (between taking the
  lock and releasing). Symptom: every new write to that book fails with
  `ChannelCustodianMetadataCommitThreadAlreadyLocked`. Recovery is Root/sudo:
  `stack.force_release_commit_lock(channel_id, node, signer=<SUDO key>)` (→ `Sudo.sudo(Metarium.
  force_release_channel_custodian_metadata_commit_thread_lock)`), where `node` is the dead holder's
  address. Like every sudo act it's the operator's **deliberate decision** (prime directive 3a) — present
  the exact call + that it frees the lock, then sign. The pallet has no lock-holder read, so identify
  `node` from who was last committing (the crashed actant); confirm the process is truly dead before
  forcing — releasing a lock a LIVE writer still holds risks two writers racing the root.
- **Key custody — GATE at creation, then INSIST until it's done.** Whenever a secret is first minted — the
  founding content keys (`found_deployment`), the sudo/custodian sr25519 seeds, a triage-agent identity, or a
  joiner's sr25519+enc_key pair (`ops/join-request.py`) — **STOP right there**: show the operator exactly what
  was created + WHERE the secret file sits, demand they back it up off-system **now**, and get their explicit
  confirmation **before continuing** to the next step. Do not narrate the rest of the workflow first — the
  backup is the gate. `ops/join-request.py` enforces this mechanically (it WITHHOLDS the shareable packet until
  `--confirm-backup "<where>"`); `found_deployment` surfaces it via `pending_key_backups`; the seeds you gate by
  contract. Both keys matter: (1) the **content read key** (sealed content is unrecoverable without it), and (2)
  the **substrate signing keys** (sudo/operator seed, validator/session/grandpa — lose them and you lose control
  of the chain + every book). A machine loss with no off-system copy is permanent data/control loss.
  After the gate, the insistence continues: `key_custody_alerts` re-emits a ⛔ on EVERY panel refresh until each
  key is **recorded as backed up** — and *recorded* means an active `credential` (of kind `encryption_key` for
  the read key, or `seed`/`*_key` for substrate keys) that carries an **off-system custody LOCATION** (a
  `custody:sealedOn`/`storedOn` edge). A credential ROW alone is **PENDING**, not done: founding auto-registers a
  locationless placeholder the instant it mints a key, and the panel keeps firing a *CONFIRM the backup* ⛔ until
  you record where it lives. Never the secret bytes. Surface it after every inventory write and at the top of
  every session until `backed_up` is true; treat a non-empty key-custody alert (MISSING **or** PENDING) as a
  release-blocker, not cosmetic. (Optional third layer: an unsealed physical master for total-key-loss recovery.)
- **Storage nodes + replication (offline durability — the long-term-storage goal):** a book's bytes can
  live on several storage nodes (local disk / LAN repo / cloud), each recorded as a yObj (a
  `storage_location` / `harddisk` asset in the inventory — that's how the operator knows where the data
  is). To put a copy on a NEW node — e.g. bring the archive HOME for offline long-term storage —
  replicate with **`stack.replicate_book(book_uuid, channel_id, dest_store, signer=…, project_path=…)`** —
  the correct operator entry point. It: HOLDS the commit-thread lock for the copy (frozen-current
  snapshot), takes the snapshot from the **latest commit yObj's root**, is **content-aware** (ports each
  leaf's sealed `source.ypath` blob — the actual media — not just the tree), streams (never materializes
  the tree), and is **resumable** via a **replication-project JSON** at `project_path` that is also the live
  **status** surface (read the JSON: `progress.{folders,leaves,blobs,bytes}` + `done`; resume by re-running
  the same path). **⚠️ Do NOT hand-roll a `tree_closure`/`root_kuri`-only copy** — that copies the folder +
  leaf *yObjs* but SILENTLY DROPS the sealed media blobs (the leaf→bytes link is `source.ypath`, a string,
  not a Merkle child) — the 530 MB → 23 KB trap a real run hit; `missing==0` on a structure-only manifest is
  a false assurance. Lower-level: `content.replicate.sync_tree(src, dest, root, home_book_uuid=<book>,
  on_progress=…, done_subtrees=…, on_subtree_done=…)` (O(delta), content-aware, resume-frontier) and the
  **Transfer concurrency**: `sync_tree` runs a bounded worker POOL by default
  (`DEFAULT_SYNC_CONCURRENCY = 8`, tunable per process with `MNEM_SYNC_CONCURRENCY`; the legacy
  `MNEM_PUSH_CONCURRENCY` is still honoured) — a full copy over the media gateway is otherwise one
  authorize-write + PUT round trip per blob. Pass `concurrency=1` for an INCREMENTAL sync of a book you
  already hold an earlier root of: the serial walk prunes an unchanged subtree with a single `has()`, where
  the pool's coordinator plans (and reads from the source) every node. `content.replicate
  .concurrency_for_delta(dest, prior_root)` is that decision written once — use it rather than guessing. The
  O(N) deep-scrub `content.replicate.replicate(..., home_book_uuid=<book>)` — always pass `home_book_uuid`
  for a content book so completeness includes the bytes. (Holding the lock blocks WRITES to the book for the
  copy's duration; a crash mid-copy leaves a stuck lock → `stack.force_release_commit_lock`.) To MOVE content (free a node / delete a remote safely),
  `content.migrate.safe_migrate` copies → VERIFIES the destination complete → and ONLY THEN deletes the
  source, so it can never lose data; bidirectional (bring home, or push back). **Storage is namespaced
  PER BOOK** (`stack.book_store(book_uuid)`, rooted at the bookUUID), so a book's blobs are isolated —
  deleting/migrating one book never touches another's content (no ref-counting). The on-chain ARIKURI set
  is the content (leaf) + commit + root kuris — NOT folder yObjs (reachable from the anchored root +
  recorded in each commit's `changed`), keeping it O(content+history) for a million-kuri book.
- **Grow to durable + reachable (a proactive offer, never a gate):** a local-only archive — one node, one
  copy — is the at-risk case. As you operate, **offer to add a cloud node**: a following **archive** node for
  full-history durability + a reachable RPC (via `metarium-chain-deployment`), and/or a **content replica** of
  the book's `root_kuri` to a cloud store. Surface the copy count as an explicit result and recommend raising
  it — **1 = at risk, 2 = good, 3 = best (optional)**. A local archive is legitimate; this is advice the
  operator accepts or declines, not a precondition for "real."
  **Scripted:** once a cloud VM exists with the chain node on it, `ops/provision-content-node.sh` stands up
  the content node end-to-end — ships the `mnem-*` source + the replicated content, builds the operator venv,
  installs systemd units for index + media, starts both (then `public-tls.sh UPSTREAM=127.0.0.1:<media-port>
  VHOST=mnem-media` for the public surface — **and run it AGAIN for the index**,
  `UPSTREAM=127.0.0.1:<index-port> VHOST=mnem-index`, with its own DNS record: a media-only public surface
  leaves remote joiners unable to mint the capability the media server requires, see the index bullet
  above). It replicates the content store, so it takes the copy count up.
- **Split a channel out to its own index/media server (on request, any time — NO code changes):** a channel
  that has been sharing the deployment's index+media pair can move to a **dedicated pair** later — the
  custodian operator asks, you offer (it's the flip side of the hosting choice made at book creation,
  Workflow 2). It works for free because **the chain is the authority both services rebuild from**: stand up
  the new pair (`ops/provision-content-node.sh` on a VM, or `ops/start-serving.sh` with its own
  `INDEX_*`/`MS_*` env + ports locally), point it at the chain, then hydrate from chain truth — replay the
  channel's commits into the fresh index (it's a rebuildable cache) and `stack.replicate_book(...)` the
  sealed bytes into the new store (content-aware — see the replication bullet above; this also raises the
  copy count while both hosts serve). Verify the new host answers against the on-chain `root_kuri`, publish
  it so `candidate_hosts(channel)` finds it, file the new `service` + `storage` yObjs in the custodian's
  inventory, and refresh the panel.
  > **The CUTOVER act is the on-chain re-publish (scale-out stages 1+2, PRs #228/#230, 2026-07-13) — and the
  > order is: new pair hydrated + verified FIRST, re-publish second, retire last.** Re-publish the channel's
  > `channel_config` with the new `index_endpoint`/`media_endpoint`
  > (`physical.channel_config.build_channel_config` → `publish_channel_config` — content-first: public yObj
  > into the channel store, `add_arikuri`, `set_functional_metadata`; custodian-only). From that block on:
  > the OLD index — IF armed with `INDEX_PUBLIC_ENDPOINT` (+ `INDEX_CLOUD_STORE_REF`) — answers **421
  > Misdirected Request** naming the new endpoint on every book-scoped route, and chain-backed clients
  > re-resolve from the CHAIN and follow within the resolver TTL (~5 min) — no restarts, no client config
  > edits (a hostile/stale 421 body cannot redirect a chain-backed client); keyless ops CLIs print a "retry
  > with `--index X`" hint instead. Before retiring anything, prove the new host with
  > `ops/verify-index-completeness.py --index <NEW> --rpc <ws> --custodian <ss58>`. Two traps: (a) an
  > UN-armed old index (guard is default-off) keeps serving the moved channel silently — a stale second
  > master; arm the guard on every index the moment a deployment has two. (b) a RUNNING app-runtime does NOT
  > refresh its install-pinned media endpoint on re-publish (known stage-2 gap) — restart the app runtime as
  > part of the move.

  If the goal is a MOVE (retire the shared host for this channel), finish
  with `content.migrate.safe_migrate` — copy → verify → only then delete — never a bare delete.
- **Authority model when adding a chain node — don't make finality WORSE.** GRANDPA needs >2/3 of authorities
  online. Adding a cloud node as a **co-equal 2nd authority to an intermittent (laptop) node is a trap: 2-of-2
  tolerates ZERO faults and needs BOTH online**, so finality stalls every time the laptop sleeps — worse than
  the 1-of-1 you started with. **Put authority on the always-on (cloud) node**, or go to **≥3 validators**
  (3 tolerates 1 down) for real fault tolerance. A cloud node can also join as a **non-authority** archive/RPC
  + content replica (durability + reach without touching the authority set). Spell this trade-off out before
  the operator picks — and if they choose 2 co-equal anyway, say plainly that finality now depends on the
  laptop being up.
- **RECOMMENDED topology — cloud-primary + operator light client (avoids the 2-of-2 trap entirely).** Make
  the always-on **cloud node the sole authority + full node**; the operator's laptop runs a **substrate
  light client** (smoldot/substrate-connect) against it — NOT a co-equal validator. The light client
  warp-syncs + verifies finality trustlessly (no full local DB, no authority), so finality never depends on
  the laptop being awake, and the archivist's services connect to the chain **unchanged** (point the chain
  RPC at the light-client/gateway endpoint — the index/media/content code is not rewritten). Full design +
  the gated-gateway setup: **`metarium-chain-deployment/references/light-client-gateway.md`**. If a laptop
  validator already exists (e.g. a prior 2-of-2 run), retire it with one call —
  `sudo validatorSet.removeValidator(<laptop account>)` — to go cloud-primary. **⚠️ Cutover ORDERING
  matters** — add the cloud authority + confirm it's authoring/finalizing BEFORE removing the laptop, and
  keep the laptop voting in GRANDPA until the voter-set transition FINALIZES, or finality stalls (a real run
  hit this). The full ordering + recovery is in `metarium-chain-operator/references/lifecycle.md` (the
  cloud-primary cutover trap) — delegate the cutover to the chain skill, don't improvise it.
- **Grow to a remote validator + cloud replica — the runbook (consolidated; the pieces live in the chain
  skills, this is the order + the archivist tie-in).** Delegate the chain steps to
  `metarium-chain-deployment`/`metarium-chain-operator`; do NOT improvise them:
  1. **Build the node binary on LINUX** (the local macOS/arm64 binary isn't portable) — a GCE build VM or
     the node itself; push binary + `chainspec-raw.json` to an object store (`build-vm.sh`).
  2. **Boot the cloud node from the SAME `chainspec-raw.json`** (same genesis hash = same chain, not a fork).
     **NAT/bootnode dance:** a home/NAT'd laptop never exposes its p2p port — the **cloud node is the public
     bootnode and the laptop dials OUT** to it (reverse-dial; `lifecycle.md`). They peer + the cloud node
     syncs.
  3. **Make it an authority** (cloud-primary): on the synced cloud node `author_rotateKeys` → fund the
     validator account (`sudo balances.forceSetBalance(who: MultiAddress, new_free)`) → `session.setKeys(<rotated>, "0x")`
     signed by that account → `sudo validatorSet.addValidator(who: <account>)`. **Exact arg names matter**
     (`add_validator` param is **`who`**, not `account`/`validator_id`; `forceSetBalance.who` is a
     **MultiAddress**) — the run lost time to this; **dry-compose ALL calls before signing any** (batch
     integrity, prime directive 3a). See `metarium-chain-operator/references/pallet-api.md`.
  4. **Session-boundary delay is NORMAL, not a stall.** A new validator's queued keys activate at the **next
     session boundary** (`Period` blocks, e.g. ~100 ≈ 10 min) — `QueuedKeys`/authoring won't show it
     immediately. It's **pending, not stuck**; confirm authoring after the rotation.
  5. **Content replica** — replicate each book to the cloud store with **`stack.replicate_book(...)`**
     (content-aware: ports the sealed media blobs, NOT a `tree_closure`-only copy; lock-held + resumable —
     see the replication note above). This takes the copy count up (**1 at risk · 2 good · 3 best**).
  6. **FILE THE GROWTH INTO THE INVENTORY BOOK + ANCHOR** — the cloud device, the validator service, the
     cloud `storage/` (bucket), the validator address, the region `location`, and any new credential, via
     `physical.bootstrap.record_growth(inventory, signer=…, committed_at=…, …)`. The book is the source of
     truth (the run's failure was updating only the panel) — then **reconcile** (Workflow 0) so panel == book,
     and refresh the panel.
- **Keep the cloud REPLICA current — it drifts (a real run hit this).** The inventory book grows on EVERY
  provisioning (step 6, an accession, any `record_growth`), so its cloud replica silently falls behind
  (a run found 233 vs 255 blobs while the panel still said "2 copies" — the copy count is record-based, NOT
  blob-completeness). After any growth/ingest, **re-sync with `ops/sync-store-to-node.sh`** (`DEP=… DEST_HOST=…`)
  — an incremental, additive rsync of the whole content store (inventory + every book) to the node; for an
  actively-growing archive, put it on a schedule (cron / launchd). **NEVER ship a store with macOS `tar`** —
  it injects AppleDouble `._*` files (a run got 119 "blobs" for 30); the store is content-addressed so rsync
  is the safe, idempotent primitive (`sync-store-to-node.sh` never `--delete`s). A periodic fixity re-hash
  (mnem-accession) is what actually *proves* the replica complete — the panel's copy count alone won't catch
  drift.
- **Mac reboot survival needs a self-contained venv (+ a chain agent).** `ops/install-reboot-units.sh`'s
  launchd agents default `VENV_PY=$ROOT/.venv/bin/python` — the Mac dev layout (repo venv + PYTHONPATH) has
  no such venv, so **build a self-contained operator venv at `$DEP/.venv`** (install the `mnem-*` packages
  into it) before installing the agents, so the index agent imports with no PYTHONPATH. The script covers
  index + media; the **chain follower wants its own launchd agent** too (a `--bootnodes <cloud>` follower) —
  add one so the whole Mac side auto-restarts. (gui agents start at login, not pre-login boot — fine for a
  personal Mac; a truly headless box wants a LaunchDaemon.)
- **Capacity:** the tree is O(folder) to list, so it scales; watch storage growth + index size.

## Decommission + restore (rare, deliberate, destructive → restorable)

Only on an explicit, confirmed request. Decommission is a **safe COLD ARCHIVE, not deletion** — it leaves a
self-describing, restorable bundle and mutates NO chain state, so `mnem-restore` brings the deployment back by
restarting. It is **bottom-up**, over the recursive authority tree (design: `docs/deployment-lifecycle.md`):
- **Each custodian → `mnem-custodian-decommission`:** connect a disk, archive every channel in its purview
  (accession + `replicate_book` + fixity-verify against the on-chain `root_kuri`), recurse the `decommission`
  directive to its sub-governors + collect their reports, tear down its services, and file a `decommissioned`
  report up to sudo. No nulling; "archived" = a storage-record status + `SourceOffline` on read.
- **Sudo → `mnem-sudo-decommission`** (gated on ALL custodians having reported `decommissioned` in sudo's own
  request book): write the **restore bundle** (chainspec verbatim + chain code@commit + archive-node DB +
  archived content + key-custody manifest — `bootstrap.restore_bundle`), then stop services + the validator.
- **FIRST, run the footprint-reconcile backstop** (`ops/cloud-footprint.py`) so you know the full cloud
  footprint before the safe catch-all: **deleting the whole ISOLATION BOUNDARY** (the dedicated GCP project /
  AWS account / Azure subscription — one-per-chain), which catches every resource regardless of the book.
  Delegate that to the chain skills.
- **To bring it back → `mnem-restore`:** restart from the bundle (archived chainspec → same genesis hash +
  archive-node DB → full ACTIVE state), re-hydrate content disk→store, verify against the chain's root_kuris.
  No reactivation step — nothing was nulled.

Update the registry at each step. Treat it like deleting production data — but recoverable.

## Gotchas (learned the hard way — 2026-06-26)

- **Reading/verifying an inventory book: LOAD the anchored root FIRST — a fresh open reads EMPTY.** A fresh
  `build_stack(...).inventory` (or any freshly-opened book) starts empty in memory — it does **not**
  auto-load the on-chain tree — so `assets_by_folder()` returns nothing until you fetch the channel's
  `custodian_metadata` (the root_kuri) and load it. Also: `record_growth` / `commit` return the **commit
  kuri** (`anchor_commit`), which is **NOT** the tree `root_kuri` — don't compare them when checking "did it
  land". A buggy read here looks identical to a failed write (empty folders, a "changed" root) and can send
  you re-seeding — or, if you then write on the empty in-memory tree, **re-anchoring empty over good data**.
  Verify a seed by loading the root and reading it back (the same-object read right after `record_growth`
  also shows it), never by a bare fresh open. (This cost a real false-alarm debugging spiral.)
- **Build the stack with `keyring_paths` (+ `vault_id`) so mints persist themselves (else keys are lost).**
  `build_stack`'s keyring is in-memory; with `keyring_paths` set every `mint_book_key` auto-persists at mint
  time, and `found_deployment` now REFUSES a stack without them. On a pathless stack `stack.save_keyring(...)`
  remains the manual load-bearing line after any mint — forget it and the process exits, the keys are gone,
  and the sealed content already anchored on-chain is unreadable (this cost a full regenesis once). See
  Workflow 1 step 5 — and record `f["keyring_locations"]` in `founding.json`.
- **`provision_principal` is provision-ONCE, and `PrincipalChannelOf` can NOT be unset.** The guard is
  `principal_channel_of(addr)` being truthy → a re-run raises (it won't re-mint an inventory). And
  `set_principal_channel` requires an EXISTING channel with no "clear" path, so you can't reset a pointer to
  empty. Consequence: a **partially-founded or messy chain cannot be cleanly re-founded** by surgery — if the
  founding skeleton got into a bad state, the clean fix is a **fresh chain (regenesis: reuse the fleet, new
  genesis)**, not trying to un-provision. Don't pre-seed a founder's `principalChannels` at genesis if you
  then intend to run `found_deployment` — genesis-seeding trips the same provision-once guard.
- **`INDEX_BOOK_CHANNELS` is JSON, not `uuid:channel` pairs.** The index runtime does
  `json.loads(INDEX_BOOK_CHANNELS)` → pass `{"<book_uuid>":<channel>,…}`, NOT `uuid:ch,uuid:ch`. In a systemd
  EnvironmentFile a **bare** JSON value (not starting with a quote) is read literally to EOL, so it works — but
  a nested-quote heredoc over `ssh` mangles it silently (the service comes up "active" then crashes on the next
  read). Transport JSON to a remote env file via **base64** (decode on the node), never inline quotes; then
  restart + confirm the service STAYS active (systemd reports `active` briefly before an on-read crash).
- **The build VM's service account has NO GCS write scope.** You can build on `mnem-build` but `gsutil cp … gs://`
  from it 403s ("Provided scope(s) are not authorized"). Route artifacts through a host with write access
  (your local user account, or a node SA that has it): stage the file world-readable on the build VM → `scp`
  it local → upload from local. (Reads work from the build VM; only writes are scoped out.)
- **Ports 8066/8067 are canonical — but the desktop app may hold them.** :8066 (media) + :8067 (index) are
  the canonical ports AND the propertyBook/mnem desktop app's (`pbmedia.server` on :8066, its index on
  :8067). Prefer them, but if that app is running, a second instance's `bind` collides (or your probe hits
  the wrong server → silent 404). `ops/start-serving.sh` handles this: it tries :8067/:8066 FIRST and
  auto-dodges to the next free port only when one is in use, reporting the dodge. Use it rather than
  hand-picking ports; read back the actual ports it printed before probing.
- **The live runtime ≠ the dev branch.** Before a forkless chain upgrade, confirm which branch is ACTUALLY
  live by querying the chain (`state_getRuntimeVersion` + `state_getMetadata` for the call/storage you
  expect), and **rebase your change onto that branch**. We nearly built spec-102 on the wrong (spec-100)
  base, which `setCode` would have rejected. `spec_version` must strictly increase.
- **A migrating upgrade gets a devnet rehearsal.** For any upgrade with an `on_runtime_upgrade` migration,
  rehearse the whole `setCode` on a throwaway devnet (start at the old spec → upgrade → verify the
  migration backfilled + the chain keeps finalizing) before the live submit. Additive (new-storage-only)
  migrations can't hit the decode-panic failure mode, but rehearse anyway.
- **Cross-language contracts have a golden.** The capability (HMAC), the content-address (blake3), and the
  signed request (ed25519 + delegation) each have a **Python-minted golden the Rust media server verifies**
  — when you touch either side, keep the golden green (it's how Python↔Rust stay byte-compatible).
- **Pause before billable/live/irreversible.** Start only the build VM (`mnem-build`); never the live chain
  VMs. Re-confirm right before a live `setCode`. Tear the build VM down after.

## What "getting it right" looks like

- You recalled the registry + ran Workflow 0 first; provisioned only what was missing.
- The registry reflects reality for each NAMED archive (mode, chain, storage, channels, keys).
- The archive is persistent + healthy; no live infrastructure was disturbed; chain work was delegated.
- Nothing destructive or costly happened without the operator's confirmation.
- Sealed bytes end-to-end, the three gates intact.
