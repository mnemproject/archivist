# Join discovery — typed, custodian-curated discovery before join

**Status:** plan of record (2026-08-06), NOT yet built. Execute via mnem-build-loop, PR-by-PR, cross-repo
(mnem-archivist + mnem-cloud), each PR review→merge on green.

## Problem

Today an operator files `join_project` with a `project_id`/`project_uuid` they GUESS. They have no way to
learn the real project/book coordinates, and the custodian has no way to selectively tell them. (The
fragility of that guess is what the #405 / 2026-08-05 `ChannelNotFound` fix worked around on the custodian
side — see the join-project-channelnotfound memory.) We want the operator to JOIN against **ID'd** coords
that the custodian **deliberately shared**.

## Principle: chain vs ledger — the layer distinction (user ruling 2026-08-06)

**Only BOOK/CHANNEL access is on-chain.** A channel's actant (write) / listener (read) sets are the sole
membership that exists on chain. A **project is an inventory-book construct** — `project`, `project_uuid`,
`book_registration`, `app_role` are ledger records the custodian keeps; there is NO on-chain project
membership. Consequences, applied throughout this design:

- **IAM add/remove operates on BOOKS only** — the only sets that exist to mutate. No project-level
  add/remove controls, ever.
- **Project-level membership is a DERIVED VIEW**: the union of the project's books' on-chain memberships
  (computed by joining `book_registration` rows → per-channel actant/listener reads), shown read-only.
- The ledger's `app_role` records are **roles that translate** into per-book grants (join_project files an
  `app_role` and then grants writer on the data book) — the UI labels them as ledger records, never as
  chain state. A divergence between the role view and the seat union is custodian signal, not an error to
  auto-heal.
- **UNIFY with the existing YIP-0021 role machinery — never a parallel mechanism** (user ruling
  2026-08-06). `physical/app_role.py` + the inventory quartet already own roles end-to-end:
  records keyed by **`app_id` (= project_id), not project_uuid** (`list_app_roles(app_id=…, operator=…,
  subtree=…)`); **state lives in the path** (`app_roles/active/` vs `app_roles/revoked/`, no status field);
  revocation = `revoke_app_role` (a leaf MOVE, exists today); stored records carry RAW DECLARED roles, the
  `ROLE_IMPLIES` lattice (`expand_roles`) expands at CHECK time only. Everything in this design reads roles
  via `list_app_roles` and mutates them (if ever) via `file_app_role`/`revoke_app_role` + the whoami
  re-file (`assign_operator_to_project`) — the join_flow path. The `operator_seat` member registry
  (`list_operator_seats`) is the natural source for the IAM "add operator" picker (choose a governed
  member, not paste a bare ss58).

## Principle: custodian curation

Discovery is **human-curated**, not a raw dump. The custodian console shows the human the real list from
their inventory book; the human **hand-picks a subset**; only that subset is delivered to the operator. The
operator only ever learns about what was deliberately shared. This rules out an operator self-service
directory read for this flow (that would bypass curation) — deferred.

## The flow

```
operator ──(1) discover {scope:"projects"} ─────────▶ custodian console
                                                       │ Projects checklist ← list_projects tool
                                                       │ human ticks a SUBSET, "Share selected"
operator ◀─(2) share_discovery: [{project_id,uuid}] ──┘ (sealed into operator's principal book)
operator ──(3) discover {scope:"books", project_uuid}▶ custodian console
                                                       │ Books checklist ← list_books tool (uuid + desc)
                                                       │ human ticks a SUBSET, "Share selected"
operator ◀─(4) share_discovery: [{book_uuid,desc,ch}]─┘
operator ──(5) join_project (chosen project_uuid) ───▶ console Approve → toolbox (already fixed)
         └─   connect_book (chosen book_uuid + ch) ──▶ console Approve → fulfil_connect_book
```

## Decisions

1. **Discovery = a new typed `discover` request kind** (not the message/correspondence lane). Rationale: the
   console needs a structured, per-scope **selection UI**, and the shared payload is structured coords the
   operator consumes programmatically — a free-text reply can't carry that cleanly. One kind with a `scope`
   param (`projects` | `books`) rather than two kinds — one vocab entry, one validator, the console branches
   on scope. **The `target` is PINNED, not free** (settled in B1): `"projects"` for the projects scope, the
   `project_uuid` for the books scope — `physical.requests.discover_target`. `target` sits in
   `build_request`'s uuid seed, so a free target files ONE question under several uuids: duplicate
   curate-queue rows, each demanding its own human curation and indistinguishable from the others. B2/B4 must
   build the target with `discover_target` rather than re-deriving the convention.
2. **Book-join = the EXISTING `connect_book` kind** — no new name (user ruling 2026-08-06: "connect book
   name is fine — need not invent new name"). `connect_book` already means "grant this operator
   listener/actant on one book by uuid+channel" with its own validator + `fulfil_connect_book` composition;
   Phase C only wires it into the console's deterministic Approve path. It stays **non-delegable /
   human-gated** (it grants book access — the existing wall).
3. **Operator self-service directory: deferred.** Curation is the point; a self-service `directory/` read
   would bypass it. May add later for public/opt-in books.

## The four-mirror rule (every kind touches these together)

Adding any request kind means editing, in lockstep (else the console renders/routes inconsistently):
frontend `roles.ts` category lists · frontend `requestCopy.ts` reading · frontend `RequestDetail.tsx`
per-kind params/branch · backend `request_governance.DETERMINISTIC_KINDS` + `approve_request_params`
· physical `REQUEST_KINDS` + validator (+ bump the `request` yType `$version`) · contracts `gateway.RequestKind`.

Note `discover` is a NEW console CATEGORY — not "deterministic" (no fixed extrinsic; the human curates a
selection). The console gets a `curate` branch (checklist + "Share selected") distinct from Approve/Reject.

## PR plan

**Phase A — read tools + the custodian BROWSE UI (projects → books → operator access)**
- **A1 (archivist)** — first read-only toolbox tools in a new `custodian_toolbox/tools/reads.py`
  (register in `registry.py`). Reuse `_open_ledger_from_coords` for the ch0 coord discipline; synchronous,
  no signer:
  - `list_projects` → `[{project_id, project_uuid, display, status}]` via `inventory.list_projects()`;
  - `list_books(project_uuid)` → `[{book_uuid, channel_id, purpose, status}]` via
    `inventory.list_book_registrations`;
  - `list_book_access(channel_id)` → `{actants: [ss58], listeners: [ss58]}` via the on-chain
    `stack.mnembook.channel_actants/channel_listeners` (the ground-truth seats);
  - `list_project_roles(project_uuid)` → `[{operator, roles}]` via the ledger's `app_role` records
    (`inventory.list_app_roles`) — the role view alongside the raw seat view.
  +tests.
- **A2 (mnem-cloud)** — `ToolboxClient` methods for all four; **synchronous** session GET routes
  `GET /v1/projects`, `GET /v1/projects/{project_uuid}/books`, `GET /v1/books/{book}/access`,
  `GET /v1/projects/{project_uuid}/roles` (NOT the ChainAction enqueue path — reads are inline, modeled on
  `GET /v1/onboarding`); gateway contract + tests.
- **A3 (mnem-cloud web)** — the custodian **browse UI**: a Projects page (modeled on Books.tsx) —
  all projects → drill into a project's books (uuid, channel, purpose) → drill into a book's **operator
  access set** (the on-chain actants/listeners — ground truth). The PROJECT view shows (a) the **derived
  membership union** across its books' chain memberships (read-only, computed client- or session-side from
  the per-book reads) and (b) the ledger's `app_role` roles, labeled as ledger records. This is the
  custodian's standing inventory view, and B4's curate checklists reuse the same routes/components. +tests.

**Phase A′ — IAM: add/remove operators on the actant/listener set (custodian-initiated, on-chain)**
- **A4 (archivist)** — the missing **revoke driver**: `MnembookClient.remove_actant/remove_listener`
  (the pallet calls exist on the live chain — verified 2026-08-06: `node_removed_from_channel_actant_set`
  / `node_removed_from_channel_listener_set`), the CloudChain remove driver, and turn the deliberate
  `@tool("revoke")` NotImplementedError stub (tools/chain.py) into the real wrap. `@tool("grant")` already
  exists (ensure_actant/ensure_listener, idempotent) — no change. +tests.
- **A5 (mnem-cloud)** — the console IAM WRITE path. These are **custodian-initiated** chain writes (the
  human's click in the console IS the authorization — no operator request involved), so they ride the
  ChainAction enqueue path (record → Cloud Task → toolbox), never a synchronous POST:
  `POST /v1/books/{book}/access` `{op: add|remove, address, tier: actant|listener}` → record ChainAction →
  performer → `ToolboxClient.grant/revoke`. +tests.
- **A6 (mnem-cloud web)** — IAM controls on A3's **BOOK** access page ONLY (per the layer distinction:
  books are the only on-chain sets; the project view stays read-only derived): per book, an "add operator"
  (ss58 + tier) and per-row "remove"; each action shows the live background-fulfilment panel (the #239
  pattern) and the access list refetches when the ChainAction lands. A confirm step on remove. +tests.
- ⚠️ Honest-revocation note (surface it in the UI copy): removing a listener/actant revokes the **seat**
  (no new chain writes; the index ACL projection stops serving new reads on its next refresh), but a
  content key already delivered to that operator still decrypts bytes they already hold — true read
  revocation of past content requires key rotation, which is out of scope here (the troubleshooter/rotation
  path owns it).

**Phase B — the typed `discover` kind + curated share**
- **B1 (archivist physical)** — add `discover` to `REQUEST_KINDS` with `_DISCOVER_PARAM_KEYS =
  {scope, project_uuid?}` + `_validate_discover_params` (scope ∈ {projects, books}; books requires
  project_uuid); bump the `request` yType `$version`. `discover` is human-gated, NOT in the autoapprover
  allowlist, NOT delegable. +tests.
- **B2 (archivist toolbox + content/bootstrap)** — `@tool("share_discovery")`: takes the custodian-curated
  sublist (`projects:[...]` or `books:[...]`) + the operator + delivers it SEALED into the operator's
  principal book, reusing `bootstrap.correspondence_delivery.ResponseDeliverer`'s seal→file→anchor with a
  new structured `discovery_response` content shape (in `content/correspondence.py`, sibling of the
  free-text response). +tests.
- **B3 (mnem-cloud custodian-session)** — a `share_discovery` ChainAction path (it anchors, so it rides the
  enqueue path like `respond_to_request`): `chain_seat.share_discovery_params` mapper, `chain_actions`
  performer, `ToolboxClient.share_discovery`, and the endpoint the console posts the curated selection to.
  +tests.
- **B4 (mnem-cloud web)** — the console **curate** UI: on a pending `discover` request, load the checklist
  from A2's routes (projects: id+uuid; books: uuid+purpose/desc), tick a subset, "Share selected" → posts
  to B3. Add `discover` to the four mirrors with the new `curate` branch (not Approve/Reject). +tests.

**Phase C — join with the shared coords**
- **C1 (both repos)** — wire the EXISTING `connect_book` kind through the console deterministic path (the
  kind, validator, and `fulfil_connect_book` composition already exist — no physical/requests.py change, no
  yType `$version` bump). Adds: `@tool("connect_book")` over `fulfil_connect_book` + the four mirrors +
  `chain_seat` mapper + `chain_actions` performer + client + contract Literal (already present — verify).
  Stays non-delegable. `join_project` unchanged (our fix already made it robust; it now receives a *shared*
  project_uuid). Partial-grant on `read_write` reports `failed`, never a green `done` (connect_book's
  existing pattern). +tests.
- **C2 (archivist ops)** — operator-side glue: file a `discover` request, read the shared discovery
  response, then file `join_project` / `connect_book` with the chosen coords (via the kilai+relay lane).
  This is the seam the future mnem-operator vault skill will wrap.

## Notes

- Book "short desc": start from the `book_registration.purpose`; a richer description can later come from the
  `directory/` `book_summary` card if we want.
- Ordering: A1→A2→A3 is an independently shippable track (the browse UI has standing value regardless of
  discovery); A2's routes also feed B4's checklists. B1→B2→B3 unblock B4's share; C can proceed once B lands
  (the operator needs shared coords to join). C1 is independent of the discovery kind and could land in
  parallel with B.
- Every kind-adding PR edits the four mirrors together (see above) — the single most bug-prone part.
