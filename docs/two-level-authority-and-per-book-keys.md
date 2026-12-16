# Federated authority + per-book keys + on-chain request/fulfill — design

**Status: DESIGN (2026-07-01), approved model, to be built in phases.** Motivated by a real setup+join run
(`portkey-archives`) that exposed a too-flat authority + key model. **Scope: FUTURE foundings only** — the
existing `portkey-archives` deployment stays on the single-key model and is not retro-fitted.

## Why (what the portkey run showed)

- **One deployment-wide content key**, handed to the joiner sealed inline. The same key decrypts every book →
  the key spreads to every operator's machine, and revoking one operator means re-keying **all** content.
- **Sudo = custodian = everything.** Operator-1's single key was chain root, channel creator, and day-to-day
  operator — no separation of "grant authority" from "run infrastructure."
- **The master-key seal was hard-blocked in-agent** (sealing a master key to an inbound pubkey is a
  data-exfiltration action the sandbox blocks); the host thrashed on it.

## The model

### The invariant — a recursive tree of authorities

**Every address is provisioned with an inventory book; an address additionally gets a request book iff it
governs a tier below it.** That two-book pair is the uniform on-chain unit; a role only scales *what flows
through it* and *whether it has the downward (request) book*.

- **Inventory is universal.** Every address resolves via `PrincipalChannelOf[addr] → channel` (self-keyed;
  `set_principal_channel`, `mnembook/client.py`). It holds at minimum that agent's `conversations/`; an
  operator's also holds its infra graph + the keys only it knows. `create_principal_book` is the universal path.
- **A request book appears where an address governs subordinates.** It is *just a channel* whose configurator
  is the governor and whose actants are its immediate subordinates; subordinates `file_request` up, the
  governor processes the queue in a loop and signs the fulfilling extrinsic. It exists **iff** there is a tier
  below that must escalate an action it cannot self-serve.
- **The recursion terminates at both ends.** Sudo is the root (governs custodians → owns a request book;
  escalates to no one). A leaf actant governs nobody (owns no request book; writes up to its custodian). Every
  interior node both owns a request book (downward) and is an actant in its governor's request book (upward).
- **Escalation is one hop.** A request book's actants are exactly one tier below. An action past the owner's
  power (a leaf needing a whitelist) is **re-escalated by the owner**, not written directly to the root — the
  leaf isn't an actant on the root's book, and one-hop keeps the audit chain intact.

### Three authority kinds — and "configurator" is not a tier

Verified against the pallet (`skills/metarium-chain-operator/references/pallet-api.md`, `mnem-chain-acl`,
`mnembook/client.py`): the chain has **two chain-wide, sudo-governed sets** — `ScribeSetMap` (may-participate)
and `CustodianSetMap` (may-create-channels) — and everything else (`configurator`, `actants[]`, `listeners[]`)
is a **per-channel `ChannelInfo` field**. So there are three authority *kinds*:

- **sudo** — holds `Sudo.setKey`; the only Root origin. Owns both chain-wide gates (whitelist/promote) + the
  base-infra levers (`forceSetBalance`, `addValidator`, `setCode`). Runs the starting validator/node setup.
- **custodian** — a `CustodianSetMap` member; the only kind that can `channel_added` (create a channel). Creates
  + governs content books; owns their per-book keys.
- **agent / actant** — a scribe granted `actants[]`/`listeners[]` on specific channels; the day-to-day
  writer/reader. A leaf until promoted.

**"Configurator" is the per-channel signing identity of whoever owns a channel, not a provisioning tier.**
`channel_added(configurator)` sets `custodian = caller` and `configurator = the named param`; the hard
invariant (enforced by `stack.py::_assert_configurator`, required by the pallet) is **`channel.configurator ==
signer` for every ACL mutation**. So whoever owns a book signs its ACL with its *own* key. A standalone
"delegated configurator" (`channel_configurator_updated`) is a valid but **currently-unbuilt** shape.

**Consequence to document loudly:** because *every* address owns at least its own inventory book, every
address is in `CustodianSetMap` (needed to sign its own `channel_added`). **So custodian-set membership no
longer distinguishes governor from leaf** — the on-chain signal for "is a governor" is **owning a request
book** (being the configurator of a channel whose actants are *other* principals), not custodian-set membership.

### Per-book encryption keys

Linchpin, verified in `content/archiver.py`: a kuri addresses the **sealed blob**
(`seal(plaintext, key, AAD=channel) → content-address the ciphertext → store`). Therefore:

- A book's content is sealed with **that book's key**, so its kuris/tree/root are key-dependent → **one key
  per book, shared by all its readers** (not per-reader). Rotating a book's key **re-seals that book's content**
  (new kuris → re-anchor) — bounded to the one book. That bounded blast radius is the point.
- Each book's key is a fresh `content.crypto.generate_key()`, minted by the book's owner at creation.
- **Registry:** one `encryption_key` **credential** record per book in the *owner's* inventory book
  (`build_credential` — a custody *pointer* with a `custody:sealedOn`/`storedOn` edge, never the secret). The
  per-**content**-book registry lives in the **custodian's** inventory; each agent's own book key is in its own.
- **Keyring (local, per operator):** the key bytes live in a per-operator 0600 keyring keyed by `book_uuid`
  (replacing today's single `content.key`). Grant a reader = seal *that book's* key to their enc_key (a keyring
  of N sealed keys for N books). Revoke from book X = rotate `K_X` → re-seal book X → re-issue to the rest.

### The federation ladder + promotion

All on one chain, sudo = root; a separate chain is out of scope. Growth = sudo grants tiers:

| Tier | Level-1 (sudo) | Level-2 (owner) | Local |
|---|---|---|---|
| **Reader** | whitelist → scribe | listener on book(s) | the book's sealed key(s) |
| **Writer** | whitelist → scribe | + actant on book(s) | (write existing books) |
| **Custodian** | promote → custodian set | creates + governs its OWN channels + keys | its keyring + key registry |
| **Validator** | add to validator set | runs its own node (own compute) | — |
| **Promotion** | *(agent → custodian)*: sudo `force_add_custodian` (often a no-op) | the agent then `create_book(self)` → **its own request book** + starts a loop | grows a downward edge |

Promotion is purely additive: an agent that gains subordinates acquires a request book by creating one
(`create_book(self)`, signed by its own key) and starting its loop — the *same* path as founding, deferred.

## Channel layout — the founding + growth pattern

Numbering is **not load-bearing**: resolution is always `PrincipalChannelOf[addr]` + `serves` edges, never a
hardcoded id. The founding channels happen to get 1–4:

| # | Channel | Owner (configurator) | Actants | Exists because |
|---|---|---|---|---|
| 1 | Sudo inventory | sudo | sudo | inventory is universal |
| 2 | Sudo request book | sudo | **custodians** | sudo governs custodians |
| 3 | Custodian inventory | custodian | custodian | inventory is universal |
| 4 | Custodian request book | custodian | **its actants/listeners** | custodian governs its writers |
| 5 | Agent inventory (triage, then each actant) | that agent | that agent | inventory is universal |
| (—) | *(no agent request book)* | — | — | a leaf governs nobody — created only on promotion |

Every subsequent address gets one inventory channel; a request channel appears **only when it becomes a governor**.

## Request/fulfill — on-chain request books + per-authority loops

Governance actions that need a higher authority are **requested on-chain, not messaged out-of-band**:

- **A request is a yObj with status tracking, stored exactly like a conversation — DATE-SHARDED.**
  `PrincipalBook.file_request` / `list_requests(after=, status=)` mirror `file_conversation` /
  `list_conversations`, including the sharding: each request lands at `requests/<YYYY-MM>/<DD>/<uuid>.yobj`
  (keyed on its stable `created_at`), as a `request` yObj `{kind, target, amount?, requester, status,
  created_at}` with `status ∈ {pending, in_progress, done, rejected}`. The date shard is what lets a governor's
  book scale to thousands of requests over time (no unbounded flat folder). Auditable: the request *and* its
  fulfillment are both on-chain.
- **Every governing node runs its OWN loop.** Sudo runs a loop over ch 2; *each* custodian runs its own loop
  over its ch 4; recursively any promoted authority. These are `agent` records (`run_as_loop`) — the *same*
  loop primitive as chat-triage. It is **one parameterized loop skill** (given a request-book channel + the
  `kind`s the owner may fulfill), instanced per authority — not a bespoke skill per tier.
- **The `kind` enum is closed**, split by which authority can fulfill it:
  - **Sudo request book (ch 2)** — custodians → sudo: `whitelist_address` (`force_add_node_to_scribe_set`),
    `revoke_address` (`force_remove...`), `grant_balance` (a `transfer_keep_alive`).
  - **Custodian request book (ch 4)** — actants/listeners → custodian: `create_book` (custodian creates the
    content channel, grants the requester, mints + seals + registers its per-book key) and `grant_balance`.
- This replaces the earlier out-of-band request-packet sketch: the **join** handshake (a stranger with no
  channel access) stays an out-of-band packet; **ongoing** requests from someone already on the chain go
  through their tier's request book.

## The provisioning primitive — `provision_principal(addr, role, *, governs)`

One idempotent primitive replaces the four bespoke genesis/join sequences. It composes **existing** methods —
nothing new on the chain layer:

```
provision_principal(addr, role, *, governs, sudo_signer, addr_signer, fund_amount, committed_at,
                    governor_req_cid, governor_signer):
  if PrincipalChannelOf[addr]: raise                                       # provision-ONCE (guard: a re-run would
                                                                           # orphan the seeded inventory + repoint it)
  provision_agent(addr, sudo_signer=sudo_signer, fund_amount=fund_amount)  # fund + force_add_scribe + force_add_custodian (idempotent)
  inv_cid, inv_uuid = create_principal_book(addr, signer=addr_signer)      # ALWAYS; addr signs (configurator==signer)
  mint_book_key(inv_uuid)                                                  # its own per-book key into the keyring
  if governs:                                                             # request book IFF it governs a tier
      req_cid, req_uuid = create_book(addr, signer=addr_signer); add_actant(req_cid, addr)  # owner writes status + anchors
      mint_book_key(req_uuid); define_request_type(req_book)               # make the request book structurally usable
  if governor_req_cid:                                                    # seat it in its governor's request book
      governor.add_actant(governor_req_cid, addr, signer=governor_signer)  # write-ACL only; the req-book key is
                                                                           # sealed to addr in P1 (seal-content-key.py)
  # SHIPPED (commit a43d413). Seeding (principal yObj + role content) + the encryption_key registry record
  # (register_encryption_key) are the CALLER's next step once a stack is pointed at the book — ceremony-specific,
  # so deliberately not baked in here.
```

Who signs is **forced by the pallet, not policy**: **sudo** signs the Root gates + funding (off-cloud); **the
address itself** signs its own inventory/request book creation + their ACL (`configurator == signer`); **the
governor** signs the single `add_actant` seating the address in its request book. `role ∈ {sudo, custodian,
agent}` is a documentation/seed hint only — the actual branching is off `governs` (there is no on-chain role
field; only the two sets + per-channel ACL).

## Join handshake — reshaped

1. **Packet 1 (joiner → host):** sr25519 address + X25519 enc_key (`ops/join-request.py`).
2. **Level 1 — sudo whitelists** the joiner into the scribe set (+ custodian set only if promoting them).
3. **Level 2 — the custodian** creates/grants the channel(s) (ACL per the chosen tier), **provisions the
   joiner's own inventory book** (`provision_principal(joiner, role=agent, governs=False)` — joiners aren't
   custodians, so op-1 provisions it), and for each granted book **seals that book's key** to the joiner's
   enc_key (**human-run** `seal-content-key.py` — the agent never seals in-process).
4. **Packet 2 (host → joiner):** public chain RPC + public media URL + a **keyring** (per granted book:
   `{bookUUID, channel, sealed key, sha256}`) + the grant confirmation + the joiner's inventory channel coords.
   No single "deployment content key" line.

Public RPC + public media TLS must be stood up (operator-confirmed) **before** Packet 2 — a joiner runs no node
and fetches over the media gateway.

## Code surface (phased)

- **P0a — per-book key resolver / `KeyRing`. ✅ SHIPPED (7c626b7).** Replace `build_stack`'s single `content_key`
  with a `book_uuid → key` resolver (backward-compat: a single key = a one-default keyring). `PrincipalBook` /
  `conversation_book` resolve their key from it (`stack.key_for`). `KeyRing` (local 0600 store) done; the
  `encryption_key` credential registry read/write landed with P0d (`register_encryption_key`).
- **P0b — split founding (channels 1–4) + cloud-authoritative. ✅ SHIPPED (3584a6d).** `bootstrap/founding.py`
  `found_deployment` + operator skill: mint **sudo + custodian** keys, then **two `provision_principal` calls**
  (`sudo, governs=True`; `custodian, governs=True`) — sudo self-founds ch1/ch2; the custodian self-founds ch3/ch4
  + is seated in sudo's ch2. Each book keyed + registered in its owning authority's inventory. Cloud-authoritative
  via `mode="cloud"`. Reviewed (triage-ordering guard: `found_deployment` refuses a pre-set `stack.triage_agent`).
- **P0c — the `request` yType + request-book primitives. ✅ SHIPPED (e2588ee).** A book-local `request` yType
  (`{kind, target, amount?, requester, status}`, closed `kind` enum `{whitelist_address, revoke_address,
  grant_balance, create_book}` — since grown; the live list is `physical.requests.REQUEST_KINDS`, which gained
  `create_namespace` in NS1a), `status ∈ {pending, in_progress, done, rejected}`); `PrincipalBook.define_request_type`
  / `file_request` / `list_requests(after=, status=)` / `update_request_status` mirroring the `agent` type +
  `list_conversations` cursor (a `requests/` area). A status advance re-files the same uuid (version trail = audit).
- **P0d — `provision_principal` + per-book key glue. ✅ SHIPPED (a43d413).** The composition in `stack.py` (over
  `provision_agent` + `create_principal_book` + conditional `create_book` + `define_request_type`) plus
  `mint_book_key` + `register_encryption_key`. Provision-ONCE (guarded). Everything downstream *calls* it. Passed
  a 4-dimension adversarial review (10 confirmed findings fixed before any live caller).
- **P1 — reshaped join handshake. ✅ SHIPPED (fe20933).** `ops/join-accept.py`: two-level (sudo whitelist
  checklist + custodian ACL), Packet 2 = keyring, per-book **human-run** seal via new `ops/seal-content-key.py`
  (bound to the book with `keygrants._context`), `validate_media_url` guard (reject `pending`/non-TLS +
  loopback/private/link-local via `ipaddress`, no network I/O). Skill Workflow 1b rewritten. Adversarial
  security review: 4 findings fixed (the HIGH one = the missing per-book seal context).
- **P2 — grant tiers + op-provisions-agent-inventory + promotion. ✅ SHIPPED (5570896).** `join-accept.py
  --tier` (reader/writer; custodian = a separate promotion). `Stack.grant_on_book` provisions a newcomer's
  inventory then applies the tier ACL; `Stack.promote_to_governor` materializes an already-provisioned leaf's
  request book (owning a request book — not set membership — signals a governor).
- **P2r — the request-processing loop skill. ✅ SHIPPED (4325016).** ONE parameterized `run_as_loop` skill
  (`skills/mnem-request-loop`), registered as an `agent` record for sudo (ch2) and each custodian (ch4). Every
  fulfillment respects no-auto-sign (present the extrinsic for approval, or an operator-authorized auto-mode).
- **P3 — reads + conversations (permanent). ✅ SHIPPED (a28c3c4).** `content/remote_read.py` `RemoteReader`
  (sign→authorize→fetch-over-media→verify→unseal, all three read gates, transports injected);
  `ops/save-conversation.py` + the "every agent saves to its OWN book" universal rule; **all "beta / removed
  once stabilizes / discontinuable" framing dropped** — the loops + conversation-saving are permanent
  infrastructure inside the subnet boundary. Reviewed (round-trip + tamper + wrong-key-gate tests).
- **P4 — polish. ✅ SHIPPED (8cdc71f).** `operator-status.py` honest RPC-topology label (local node vs hosted
  RPC) + sole-authority-no-redundancy note; skill fixes (invoke `build-panel.py` directly, don't re-wrap
  `derive_panel_input`; fix the GCP project id ONCE + use it verbatim); federation ladder documented (P2).

**BUILD COMPLETE (2026-07-01):** P0a→P4 all shipped to `origin/main`, 978 tests + skill-hygiene green. Each
non-trivial phase passed an adversarial review before landing. `portkey-archives` untouched (single-key,
pre-two-level); this is the model for FUTURE foundings.

## What stays the same

- **portkey-archives** — untouched (single-key; future-foundings-only).
- **Content-addressing + anchoring mechanics** — unchanged; a book's kuris/root work as before, per-book-keyed.
- **The media/index never see plaintext** — client-side decryption; the index mints capabilities + signed GCS
  URLs; the media server 302-redirects (PR #11). Per-book keys don't change this.
- **The three read gates** — listener membership + the (per-book) key + a reachable authorizer.

## Open / deferred

- **Rotation (revoke) tooling** — documented procedure now (rotate `K_X`, re-seal book X, re-issue), tooling later.
- **Delegated configurator** (`channel_configurator_updated`) — a valid pallet shape, left unbuilt; if ever
  needed, provision it as a plain agent that happens to be named configurator on another's channel.
- **Per-reader crypto granularity** — intentionally NOT built; kuri-addresses-ciphertext makes per-book (shared
  by its readers) the model.
