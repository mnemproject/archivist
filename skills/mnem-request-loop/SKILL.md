---
name: mnem-request-loop
expose: custodian
description: >-
  The mnem-archivist's on-chain governance request processor — ONE parameterized skill, invoked IN A LOOP by
  ANY authority that OWNS a request book (sudo over its ch2; each custodian over its ch4; recursively any
  promoted governor). Reads the request book's pending `request` yObjs, fulfils the ones whose `kind` this
  authority is allowed to fulfil by PRESENTING the exact extrinsic for operator approval — auto-fulfilling
  ONLY under a matching operator-authored `decision_policy` rule, never otherwise auto-signing — and advances
  each request's status (pending → in_progress → done / rejected). Also serves the request book's `directory/`
  knowledge surface (book_summary cards) that lets agents discover which books to request. Permanent
  governance infrastructure inside the subnet boundary — not beta.
---

# mnem request loop

> **The book/key architecture this loop operates on** — custodian vs operator vs app books, the
> per-book-key encryption flow, and the join / new_project / request-process handover flows — is the
> abstract map in **mnem-chain-acl → references/book-architecture-and-flows.md** (channel-number-free).

The **governance request processor**. Requests to a higher authority are made ON-CHAIN, not out-of-band: a
subordinate files a `request` yObj into its governor's request book (`file_request`), and the governor runs
THIS skill in a loop to fulfil them. It is **one skill, parameterized per authority** — the same loop shape as
`mnem-chat-triage`, but over a request book instead of conversation transcripts.

> **Who runs this:** ANY address that owns a request book — **sudo** over its request book (ch2; its actants
> are the custodians), **each custodian** over its own request book (ch4; its actants are that custodian's
> writers), recursively any promoted governor. Each instance is registered as its OWN `agent` record
> (`build_agent(..., run_as_loop=True, trigger="chain_watch", reads_channels=[<your request-book
> channel>])`), so an operator can auto-offer to (re)start it on invocation. Distributed, not one central
> processor. Prefer `trigger="chain_watch"` (the watcher fires you on a real change — see "Running
> resident" below) over a `loop_interval` timer.
>
> **Your two parameters** (from your `agent` record + your tier):
> - **your request-book channel** — the book you process (`reads_channels[0]`).
> - **the `kind`s YOU may fulfil** — the closed set for your tier (below). A request whose `kind` is outside
>   your set is NOT yours to fulfil — leave it (it will be a different authority's, or malformed).

## The fulfillable `kind`s — by tier (closed)

> **Fulfilment executes through the ONE shared toolbox — the loop DECIDES + PRESENTS, the toolbox EXECUTES.**
> A graduated `kind`'s effect is a deterministic `@tool` in the shared **`custodian_toolbox`** registry
> (mnem-archivist `services/custodian-toolbox/custodian_toolbox/`), the SAME tools the custodian CONSOLE runs
> (via its mnem-cloud HTTP wrapper). The autoapprover Executor maps a decided request → tool params and calls
> `custodian_toolbox.dispatch(kind, ctx, params)` — e.g. `execute.py`'s `_create_book` delegates to
> `dispatch("create_book", …)`. The LANDED graduated tools are **`create_book`**, **`join_project`**, and the
> answer/reject twin **`respond_to_request`** (`tools/governance.py`) — which now takes an optional
> `deliver_response(answered_yobj) -> bool` seam (the live `bootstrap.correspondence_delivery
> .ResponseDeliverer.try_deliver`), so the tool performs BOTH acts of directive `message` below: the leaf and
> the DELIVERY. Wired the same way `deliver` is, and deliberately under a DIFFERENT name (the key deliverer's
> `deliver(book_uuid, requester)` signature is incompatible; sharing the name silently kills one of them).
> Absent ⇒ audit leaf only, i.e. the requester never sees the answer. `join_accept` (seat), the chain ops, and the
> deploy/domain tools are registered alongside. This skill's job stays the governance judgement — decide the
> policy gate (directive 1), PRESENT the exact extrinsic for approval, advance status — not to hand-fork the
> effect. GRADUATION: a novel `kind` is fulfilled by intelligence here until its path is understood, then a
> human adds a new `@tool` to the library and ships it, moving the kind onto the deterministic console path.
> The columns below name the primitive/extrinsic each tool composes (what you present); the registry is where
> that composition now lives once.

| Request book | Actants (who files) | `kind`s this owner fulfils | The extrinsic each maps to |
|---|---|---|---|
| **Sudo** (ch2) | custodians | `whitelist_address` | `force_add_node_to_scribe_set(target)` (Root/sudo) |
|  |  | `revoke_address` | `force_remove_node_from_scribe_set(target)` (Root/sudo) |
|  |  | `add_validator` | `sudo(validatorSet.addValidator(who=target))` (Root) — `target` = the joining validator's account. **Precondition:** the joiner has already run `author_rotateKeys` on its node + submitted `session.setKeys(<result>, "0x")` from that account (its OWN node-local acts, NOT this loop) and is funded. Respects `MaxValidators`; active next session (Period=100 ≈ 10 min). |
|  |  | `grant_balance` | `balances.transfer_keep_alive(target, amount)` (a transfer, NOT a mint) |
| **Custodian** (ch4) | its writers | `create_book` | CREATE via **`stack.provision_book(custodian, writers=[requester] or readers=[requester] per tier)`** — THE one book-creation primitive (channel + uuid + its OWN minted key + the creator seat + the requester seat, uniform for every book kind; see mnem-chain-acl → book-architecture-and-flows.md "The one creation primitive") — then the HANDOVER per directive 5: `content.keydelivery` to a VERIFIED principal (→ done), else the HUMAN-run `ops/seal-content-key.py`; + you `register_encryption_key`. (`grant_on_book` remains the composed helper for grant-with-principal-provisioning.) |
|  |  | `grant_read` | `stack.grant_on_book(<book channel>, requester, tier="reader")` — `target` = the **book_uuid of an EXISTING book** under this custodian; a listener seat + the key handoff per directive 5 (read access = the seat AND the sealed content key — neither alone) |
|  |  | `grant_write` | `stack.grant_on_book(<book channel>, requester, tier="writer")` — as `grant_read`, and the requester must additionally be scribe-confirmed (write is scribe-gated on-chain) |
|  |  | `grant_balance` | `balances.transfer_keep_alive(target, amount)` |
|  |  | `deploy_service` *(graduated `run_service`; the legacy name was retired in Phase 4, but `canonical_kind` still maps a historical `run_service` here)* | on `done`, ATTACH the endpoints as the request's `result` (`update_request_status(..., result={provider_ref, endpoint, public_host?})`) — that result IS the requester's services window (`ops/services.py mine` / `physical.fleet.member_services`). Fulfil = `physical.commission.commission_cloudrun(inventory, service_kind=params["service_kind"], provision=<the gcloud run deploy>, owner=requester, request=<uuid>, …)` — deploy + record atomic (docs/cloud-orchestration-plan.md §4). RE-CHECK every `params` value against the closed vocabularies at fulfilment (the x:enum wall); reply with the endpoints on `done`. NOT chain-signed — but it spends the custodian's cloud money, so present-for-approval (or a `decision_policy` quota). |
|  |  | `stop_service` | flip the `cloudrun_service` record's status (`file_cloudrun_service` supersedes; `target` = its provider_ref) THEN the actual stop — book-driven, intent recorded first |
|  |  | `resume_service` | **the INVERSE of `stop_service`** — bring a suspended service back; `target` = its provider_ref. Flip the `cloudrun_service` record's status back to running (`file_cloudrun_service` supersedes) THEN the actual resume — book-driven, intent recorded first. Spends cloud money → **ALWAYS human-gated** (not on the autoapprover's `SUPPORTED_KINDS`). |
|  |  | `expose_service` *(graduated `publish_application`; `canonical_kind` maps a historical `publish_application` here — fulfilment is `physical.publish.fulfil_publish_application`)* | `deploy_service` + the subdomain: the custodian's Cloudflare API maps `params["subdomain"]` → the Cloud Run URL; the record carries both endpoints; `ingress: public` is the explicit tier |
|  |  | `retire_domain` | **the INVERSE of expose_service's subdomain step** — unmap a published host; `target` = the **host FQDN** (e.g. `family-site.example.org`). Fulfil = `physical.publish.fulfil_retire_domain(inventory, request, cloudflare=…, held_domains=…, signer=…, committed_at=…)`: flip the `domain_mapping` record to `status="retired"` (book-driven — intent recorded FIRST, like `stop_service`) THEN delete the CNAME so the host stops resolving. The **PERMANENCE GATE refuses a MAINNET host** (`DomainMappingError` — a mainnet URL binding is permanent; only testnet hosts retire). Append-only (the retired record stays in history). Touches DNS (a destructive teardown) → **ALWAYS human-gated by an enforced wall**: `retire_domain` is in `physical.policy.NON_DELEGABLE_KINDS` (alongside `reset_book` / `revoke_address` / `decommission`), so no standing allow-rule can ever match it — `decide()` force-ROUTEs to a human regardless of policy AND regardless of the autoapprover's `SUPPORTED_KINDS`. |
|  |  | `stream_capability` | self-serve a media-server PUSH capability for a media/stream book — `target` = the **stream book_uuid**; `params.ttl_seconds` optional (clamped to a bounded max). Fulfil (autoapprover `Executor._stream_capability`): **(1) THE ACL GATE** — re-verify on chain that `requester` is an ACTANT of the target book (`channel_for_book` → `channel_actants`); a non-actant → NEVER mint, ROUTE citing it. **(2)** MINT a scoped, short-lived token custodian-side (`index.capability.CapabilityMinter` over the deployment `INDEX_CAPABILITY_KEY` — that key NEVER leaves the process). **(3)** DELIVER it SEALED to the requester's verified enc_key into THEIR principal book at `capabilities/<book>.yobj` (`content.capdelivery` → `delivered`, `result={book_uuid, exp}` — the token is NOWHERE world-readable, only in the sealed grant); no verified enc_key → a seal task (`in_progress`). The streamer runs `ops/request-capability.py` (file → poll → unwrap → token file for `ops/stream.py`). |
|  |  | `pull_request` | **merge a proposed change set into a kilai repo book** — `target` = the repo **book_uuid**; the record lives in the PER-BOOK numbered queue `requests/<book>/pull-requests/<N>.yobj` (read via `list_pull_requests(target_book=…)`, NOT the dated `list_requests` cursor lane; advance via `update_pull_request_status(book, N, …)`). `params` carries the proposal: `{branch, to_commit_kuri}` (an actant's feature branch — its commits anchored on the book, MAIN untouched) or `{to_root_kuri, merge_state_path}` (a kilai fork's deferred conflict / a non-actant's uploaded bundle). **PR-filing triggers** (a contributor's `kilai push` surfaces one of): a merge **conflict** (deferred `vcs_merge_state`), **no write-actant** on the target (a lane with NO producer yet — a seatless push raises `CallForbidden` rather than filing; PR D of docs/kilai-pr-design.md wires `stage_contribution`), or **contention** — `push` returned `"contended"` because another writer held the commit-lock through the bounded retry (the lock-ownership rule; kilai declines to jump an in-flight commit). In every case the merger merges once the lock is free. Fulfil (**the MERGER — ALWAYS human-gated**, see below): **(1) REVIEW** — diff by KURI, never by branch name: `GitBook.diff(params["base_commit_kuri"], params["to_commit_kuri"])` (Merkle-pruned, keyless; read every change). If `base_commit_kuri` is not an ancestor of the tip (the base is re-read when the PR is filed, so a writer who landed in between moves it), that diff shows THEIR work as reversions — diff against the merge base instead, and read the extra rows as noise rather than as the contributor proposing to undo anything. **(2) MERGE** — `stack.rescue_stranded(book, ch, branch=params.get("source_branch") or "main", local_root=params["to_root_kuri"], merge=True, key=…, signer=…, author=…, committed_at=…)`. That ONE call is the bundle-lane merge: it reads the proposal's head out of `to_root_kuri`, files a `rescue-*` ref at it (grafting the unfiled ancestor commits in the same flip), anchors that flip, and merges home — a conflicted merge is report-first, leaving the rescue branch anchored for a later `vcs_merge`. Do NOT reach for `vcs_merge` with `source_branch`: that ref does not exist on the target (see the warning below). ⚠️ **And ASSERT `head@to_root_kuri == params["to_commit_kuri"]` before you merge** — the merge reads the head out of `to_root_kuri` and never consults `to_commit_kuri`, so that equality is the merger's ONE wall between "the tip I reviewed" and "the tip that lands". Nothing downstream checks it for you. ⚠️ **`params` from a kilai push handoff carries `source_branch`, NOT `branch`, and it names a branch on the CONTRIBUTOR'S FORK — there is no such ref on the target, because the handoff happens precisely when the anchor did NOT land.** Merging `params["source_branch"]` on a `push("main")` handoff is `main→main`: an empty diff, a no-op merge, and a PR marked `done` with the contribution silently dropped. `to_commit_kuri` is the authoritative pointer; `to_root_kuri` is the fork root that makes `merge_state_path` resolvable. Only a PR whose commits were ANCHORED on the target as a feature branch (`stack.vcs_branch` + `vcs_commit`, MAIN untouched) carries a mergeable `branch`. — **but prefer `ops/kilai.py pr merge`, which now exists (#606) and does all of this WITH the stale-tip refusal, the self-approval wall and the vessel handling.** The hand-rolled sequence above is the fallback for a hand with no CLI; it has no guard, so if you run it yourself you own the `head@to_root_kuri == to_commit_kuri` check. Full recipe: **mnem-kilai** §"REVIEW and MERGE a pull request" — ONE anchored flip through the pinned-base discipline (docs/anchor-concurrency-audit.md); a conflicted merge is report-first — resolve via `resolve_merge`/`finish_merge` or reject. **(3)** `update_pull_request_status(book, N, "done", result={merged_into, merge_kind, merge_commit_kuri})` (or `"rejected"` citing why). NOT on the autoapprover's `SUPPORTED_KINDS` — no `decision_policy` rule can auto-sign a merge; the executor cannot execute the kind (`tests/test_pull_request_governance.py` locks this). |
|  |  | `reset_book` | **RESET (clear/format) a mnembook** — advance its main to a fresh root that DROPS the current content (the old content stays in immutable history; main just stops referencing it). `target` = the **book_uuid**. This is the ONLY sanctioned path that sets `anchor_book(allow_reset=True)` — the constructive-transition gate (docs/anchor-concurrency-audit.md rule 3) refuses a silent content-drop otherwise. Fulfil = **PRESENT `Stack.reset_book(book, ch, key=…, signer=…)`** (the sole `allow_reset` caller) for operator approval. **ALWAYS HUMAN-GATED, never auto-signed** — "like formatting a disk": the double-confirm is the request PLUS the operator's approval of this destructive anchor. NOT on `SUPPORTED_KINDS` (`tests/test_reset_book.py` locks this). Treat with the gravity of `revoke_address`/`decommission`. |
|  |  | `new_project` *(graduated `create_app`; `canonical_kind` maps a historical `create_app` here)* | **stand up a new project's software outcome** (PR #140) — `target` = the **project id**; `params` = `{owner, subdomain}` (the `runtime_address` is NOT requester-supplied — the custodian MINTS it at fulfilment). Fulfil = the custodian sequence, NOT one call: **(1) MINT the runtime identity** — a fresh sr25519 key (custodian-held, `<deployment>-<app>-runtime.json` 0600) → `stack.provision_agent(runtime_addr, sudo_signer=<sudo>, fund_amount=…)` (fund+scribe+custodian); **(2) SEED a forkable bootstrap template** if none exists — `ops/app.py setup-template` needs a non-empty seed (an all-empty template is unforkable, gh#143); the deployable starts as **`apps/starter-fastapi/`** (a runnable FastAPI Cloud Run shell — build→200, so the app serves the moment its host maps, not a 502ing empty book); **(3)** `ops/app.py create --app-id <target> --owner <params.owner> --runtime-address <minted> …` (env `APP_SHARED_INDEX_ENDPOINT`/`APP_SHARED_MEDIA_ENDPOINT`/`APP_DEFAULT_DOMAIN`) → stands up BOTH app books through **`stack.provision_book`** (the one creation primitive): the CODE book = a fork seed (template content RE-SEALED under the book's own fresh key; owner seated writer) and the DATA book = an empty seed (own fresh key; runtime seated writer) — then registers the app. After it returns, the only key work left is the HANDOVER: deliver the code key to the owner (directive 5) and HOLD the data key for the runtime (injected at deploy). **ALWAYS HUMAN-GATED** (not on `SUPPORTED_KINDS`). **RUN IT HEADLESS** — the orchestration chains many extrinsics and a laptop→cloud RPC call overruns a ~2-min foreground limit, killed mid-anchor; launch in the background + poll. A timeout is NOT failure — **resume from on-chain state, never blind-retry the whole `new_project` flow** (`fork_book` isn't idempotent → a duplicate code book): re-run only **`install_app`** over the already-created books (pass `data_book={…}` to ADOPT the data book; its seats are idempotent now, so a resumed install re-asserts them harmlessly). It only RECORDS a deploy plan — the actual Cloud Run deploy + host map is a separate `expose_service`. Full playbook: **mnem-application-creator**. |
|  |  | `issue_email_address` | **issue an email ID under a held apex, mapped to the requester's principal** (the envelope service — docs/envelope-build-plan.md). `target` = the full address (e.g. `you@example.org`); `params` = `{local_part, mail_domain}` (closed shape). Fulfil = `physical.email_route.fulfil_issue_email_address(inventory, request, signer=…, committed_at=…)`: resolves the ACTIVE `held_domain` whose `email.mail_domain` matches (no match → reject — the apex isn't mail-enabled), files an `email_route` (address → requester's principal, `issued_via=<request uuid>`), advances to `done` with the address in the `result`; the standard delivery carries the confirmation to the requester's principal book. **The REDIRECTION WALL** (`check_route_change`, re-checked at file time): a LIVE address can never be re-mapped to a different principal — retire first, then re-issue; mail redirection is always a visible two-step in the record trail. **Human-gated for now** — not on the autoapprover's `SUPPORTED_KINDS`; deliberately NOT in `NON_DELEGABLE_KINDS`, so an operator-authored `decision_policy` rule CAN delegate issuance in a later build. Inbound delivery for issued addresses (the postoffice drain into the operator's correspondence) is PR 3 of the envelope build. |
|  |  | `message` | **a free-text note from a requester — ANSWER it, do NOT fulfil an extrinsic.** `target` = your request book; `params` = `{body, subject?}` (a closed shape, re-checked at drain). There is no extrinsic. **Answering is TWO acts — do BOTH, or the requester never sees your reply:** **(1) RECORD** — read `params.body`, then `physical.requests.respond_to_request(msg, "<answer>", at=<iso>, status="closed")` (or `"rejected"` to decline WITH a reason) and re-file it (`inv.file_request`): supersedes the SAME creation-date leaf on YOUR request book (`response` + `responded_at` + terminal status) — the AUDIT TRAIL. **(2) DELIVER** — `bootstrap.correspondence_delivery.ResponseDeliverer(stack, <your signer>, verify=…).try_deliver(answered)`: seals the answer into the **REQUESTER's OWN principal book** at `/correspondence/<uuid>.yobj` (sealed to their `enc_key`, filed PUBLIC, anchored) — the SAME shape as `content.keydelivery`. ⚠️ **Step 2 is NOT optional. A REMOTE requester CANNOT read your request book — they hold no content key for it (their ingress seat lets them WRITE a request, not READ the book back). Re-filing only step 1 leaves your reply where they can never see it (the #1 silent-fail of this kind).** The request-book leaf is the audit trail; the principal-book leaf is what the requester actually reads (`ops/read-correspondence.py`). `try_deliver` returns **False** (an unverified / enc_key-less principal, or you don't hold their principal-book key) → DEFER to a human seal, exactly like an undeliverable book key. And step 2's delivery **must PROJECT to the master index** like every other delivery — the standing discipline is **write-through**: build the loop's stack with `index_pusher=pusher_from_env(...)` (the same contract as directive 5's ⚠️) so the delivery anchor pushes the projection, or a remote poll resolves a STALE root and reads nothing. Delivered from a pusher-less stack? Backfill `ops/sync-index-projection.py push --book-uuid <their principal book> --channel <n>`. If `in_reply_to` is set, read that prior request for context. It reaches `closed`/`rejected`, never `done` (that's for typed actions with a `result`). **NEVER auto-answered** — not on `SUPPORTED_KINDS`; there is no `decision_policy` for prose, every message is the operator's call. The full flow (operator contact + custodian respond + threading) is the **mnem-correspondence** skill. |

**The `request` yObj — what a requester files** (`physical.requests.build_request`; schema in
`services/physical/physical/requests.py`). Required fields: `kind` (closed vocab — the table above plus
`decommission`/`decommissioned`), `target`, `requester` (the filer's ss58, an actant of the request book),
`created_at` (ISO — the STABLE shard key), `status` (`pending`). Optional: `amount` (plancks, `grant_balance`
only). **There is NO separate book-name or book-type/taxonomy field** — `target` carries the subject, and its
meaning is per-`kind`: an ss58 (`whitelist_address` / `revoke_address` / `grant_balance` / `add_validator`),
the **label/purpose string** of the book to create (`create_book`), the **book_uuid of an EXISTING book**
under this custodian (`grant_read` / `grant_write` / `stream_capability` — the media/stream book to push to),
or a **host FQDN** (`retire_domain` — the published host to unmap), or the **new namespace path**
(`create_namespace`). **Namespaces:** `new_project` and `create_book` take an optional `params.namespace` (the parent namespace path, e.g. `/team`; the toolbox and the autoapprover place the book or project under it from NS2a — it must already exist, active in the ledger and marked on chain, or the ask is routed back with nothing made; the console carries it from NS3, and NS1b makes it required), and a new namespace is its own non-delegable kind, `create_namespace` (target = the new path, params exactly `display`, `sealed`, `admin`). `create_namespace` is in `NON_DELEGABLE_KINDS`, so no
`decision_policy` rule may cover it. `design_namespaces` (mnem-core 0.26.0: a whole namespace design as one request; target = the base namespace) is in it too: never approve or carry one out from this loop, leave it for the custodian, who approves that exact plan in their console or arann inbox (docs/design/design-namespaces-toolbox.md). The performer of a `create_namespace` is the toolbox `create_namespace` tool given the request's
`request_uuid`, `requester` and params (NS2b): keyed on the request (a re-drive adopts), `sealed` seals the channel
on chain, `admin` seats the requester as an actant (a governor of everything placed in it). Each `new_project`,
`create_book` and `create_namespace` fulfilment records a `governor_check` in its audit (plan §A.4) — whether the
requester governs the target namespace; it decides nothing until N4. A FILED `create_book` names a project, or a namespace and NO project (NS1c, `physical/requests.py` `_validate_create_book_params`; with no namespace the project stays required). Such a projectless book (`/entities`' volume, a team's shared volume; file it with `--namespace /entities` and no `project_id`) is approved by the custodian by hand (the local arann inbox carries it out with the toolbox's own `create_book`, `services/arann/arann/toolbox.py` `Requests._approve_by_hand`), and it is never covered by a standing rule, even for a member of a project living in that namespace (`physical/policy.py` `is_projectless_namespace_book`, Q-A3; D7: every book has exactly one namespace, a project is optional).

**How a REMOTE member files one (no infra, over HTTP):** `POST /books/{request-book}/ingest` on the
custodian's index with `filer="request"` and ONE `application/json` item carrying the fields above (R3
device-signed; the member is an actant of the request book). The drain rebuilds the yObj server-side
(closed vocab), forces `status="pending"`, and requires `requester` == the authenticated address — then
files it at the exact shard path this loop's `list_requests` walks. A local authority still uses
`file_request` directly.

**Decommission choreography (bidirectional — deployment-lifecycle.md §4).** Two kinds flow across the tree; ANY
authority's loop handles both in its OWN request book:
- **`decommission` (a DIRECTIVE from your parent, filed DOWN into your book):** your parent (its actant seat lets
  it write) asks you to shut down gracefully. You fulfil it by running the **custodian-decommission flow**
  (`mnem-custodian-decommission`): recurse the directive to YOUR sub-governors, archive every channel in your
  purview to the connected disk (accession + `replicate_book` + fixity-verify), then advance THIS request to
  `done` and file a `decommissioned` REPORT up into your parent's request book. Destructive — PRESENT each step
  for operator confirmation (it never auto-tears-down).
- **`decommissioned` (a REPORT from a subordinate, filed UP into your book):** tally it. Your decommission gate =
  every subordinate (the actant set below you) has a `decommissioned` report at `status=done` before you
  decommission yourself. This is data in your own book — you never read a subordinate's book for the gate.

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous, or
when the user asks what's happening; mark the active phase with `▶`.

```
  ┌─────────────────────────────────┐    ┌──────────────────────────────┐
  │ 1 · Drain the ingest spool,     │    │ directory/ — book_summary    │
  │ then read YOUR request book     │    │ cards (the discovery surface)│
  │ pending, oldest-first (cursor)  │    └──────────────────────────────┘
  └────────────────┬────────────────┘
                   ▼ route by `kind`
    outside my set ──▶ skip (another authority's — don't reject)
                   │ in my set
                   ▼
  ┌─────────────────────────────────┐
  │ 2 · in_progress → judge         │  requester entitled? target sane?
  └────────────────┬────────────────┘
                   ▼ policy gate (decision_policy rules)
    allow hit ──▶ auto-fulfil (cite rule)    reject hit ──▶ rejected
                   │ miss / non-delegable kind
                   ▼
  ┌─────────────────────────────────┐
  │ 3 · PRESENT the exact extrinsic │──▶ done / rejected → log session
  │ operator yes → submit           │
  └─────────────────────────────────┘
  `decommission` directive ▶ mnem-custodian-decommission · `decommissioned` reports = your gate tally
```

> **Service-deploy kinds NEVER auto-fulfil — even with an allow rule.** The auto path is gated by an
> AUTO allowlist (the reference auto-approver's is `{grant_balance, create_book, grant_read,
> grant_write, stream_capability}`); a matched `allow` rule for a kind OUTSIDE it still **routes**
> (`decision.decide` → ROUTE, not AUTO). So `deploy_service` / `expose_service` / `stop_service` (they
> spend cloud money + expose endpoints) ALWAYS reach step 3 for a human — `create_book` auto-completes in
> seconds while a service deploy sits `pending` until the operator runs this loop. A requester should
> expect that gap.
>
> **Narrow rules (`NARROW_AUTO_KINDS`: `deliver_message`, `update_whoami`, `request_keys`).** No `decision_policy`
> applies; the Executor's hard-coded rule decides and routes everything it does not pass. `request_keys` (a seated address
> asks for a book's key; the toolbox reads the chain at request time): delivered → `done`; a refusal that can never
> succeed by waiting (no seat now, identity revoked/rotated/retired, an agent asking as a namespace actant) → `rejected`
> with the reason in `result.request_keys`; anything that may recover stays `pending` for you (the classification is
> `seat_keys.REFUSAL_FINAL`). Kill switches: `AUTOAPPROVER_REQUEST_KEYS=0`, `AUTOAPPROVER_SELF_PUBLISH=0`. It needs the
> people directory env (`AUTOAPPROVER_PLACEMENT_DEPLOYMENT` or `AUTOAPPROVER_SEAT_DEPLOYMENT`) and a key deliverer, else it routes everything to you.
>
> **`stream_capability` — the leash decides auto-vs-human; the ACL gate is the HARD wall (always).** It
> IS in the AUTO allowlist, so an operator who files an `allow stream_capability` `decision_policy` rule
> (`ops/file-request.py`-style policy authoring — see the mnem-arann skill) lets streamers self-serve without
> a prompt. But the security wall is NOT the policy: before minting, the executor RE-CHECKS on chain that
> the requester is an ACTANT of the target book (`Executor._stream_capability` → `ActantGate`). A
> non-actant is **refused and routed even when an allow rule matched** — defense in depth, exactly like
> the x:enum / non-delegable walls. The deployment capability key never leaves the custodian's process;
> only a scoped, short-lived token is delivered, and only SEALED to the requester's verified enc_key.

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example, mid-cycle:

```
Request loop cycle · <custodian> request book             [3/6]
  ✅ 1  pending requests read — 4 new since cursor
  ✅ 2  grant_read <book> — policy allow hit, fulfilled (rule cited)
  ▶️ 3  create_book "field-notes" — presenting extrinsic…
  ⬜ 4  seal-content-key.py handoff (human-run)
  ⬜ 5  statuses advanced — no stuck in_progress
  ⬜ 6  session logged to conversation book
```

## The directory — the request book's knowledge surface

Alongside `requests/` (the ask surface), your request book carries a `directory/` area of **`book_summary`
cards** (`physical.directory`, `/ytypes/book_summary/`) — ONE card per content book, at
`directory/<aa>/<bb>/<book_uuid>.yobj` (aa/bb = `book_uuid[:2]`/`book_uuid[2:4]` — UUID-keyed shard, NOT
date-sharded: re-filing the same book supersedes in place, and the version trail at that leaf IS the
description's history). Agents WITHOUT access to a book read the directory to decide which books to ask
`grant_read`/`grant_write` for — the request book's actant set is the whole tier below you, so a new agent's
FIRST grant (actant on your request book) bootstraps discovery AND the ask on one surface. Full design:
`docs/subnet-discovery-and-consent.md`.

- **Who writes a card:** any actant that worked in the described book — the norm is **"leave the campsite
  mapped"**: refresh the card on session end (`build_book_summary` → `file_summary`). Your loop MAY backstop
  by regenerating the derived `structure` facets for cards whose pin has drifted.
- **VERIFY before accepting:** a card claims `summarized_by` (an ss58). Check ON-CHAIN that it is an actant of
  the DESCRIBED book's channel before accepting the card — a request-book actant can write into `directory/`,
  but only someone who could actually work in the book gets to describe it.
- **Listing altitude is the custodian's per-book CHOICE:** a sensitive book can stay unlisted, or be carried
  name-only (identity + `one_liner`, nothing more) — the altitude is simply what the writer includes.
- **Staleness is measurable:** every card pins `as_of_root_kuri`. Compare it against the channel's CURRENT
  custodian metadata on-chain (`channel_custodian_metadata(channel_id)`) —
  `summary_is_stale(summary, current_root_kuri)`. A stale card is a refresh candidate, not a lie.
- **Reading:** `list_summaries()` (full enumeration) or `read_summary(book_uuid)` (deterministic point lookup).

## Which door: the CONSOLE's actor vs the CUSTODIAN's credential (2026-08-18)

There are two ways a governed request gets fulfilled, and reaching for the wrong one wastes an outage.

**The console path.** `POST /v1/tools/{kind}` and the session's `/v1/requests/{uuid}/decision` sit behind
the web BFF, which authenticates a signed-in human and stamps `X-Mnem-Actor` — JSON `{user_id, email,
org_role}`. That header records **which PERSON decided**. An agent is not a person and is not the console,
so **no value it puts there is true**; stamping one forges the accountability record on a governed act.
The contract says it outright: "the BFF is the sole gatekeeper: it stamps X-Mnem-Actor". If a route
demands that header, you are at the console's door.

**The custodian path — the one an agent uses.** The custodian does not go through the BFF at all. It runs
the toolbox LOCALLY with its own credentials, and **there is no actor header because the credential IS the
identity**. The operator files the ask on-chain, the custodian executes it, the request book records both.

Escalate to the console ONLY when the estate's policy genuinely requires a HUMAN decision recorded for that
kind. A routine service deploy the operator already requested is not one — that is exactly what the
operator-files / custodian-fulfils split exists for.

**Close the loop, or the book lies.** A fulfilled request left `pending` claims an outstanding ask that was
carried out. `physical.requests.respond_to_request` builds the answered yObj (preserving uuid / created_at /
kind / target / requester) and it is re-filed at the SAME date-shard leaf — a new immutable version at one
path, so the version trail IS the audit log. Two API shapes that cost a round trip each: the leaf path is a
pure function of `(uuid, created_at)`, so `get_request` needs BOTH; and `Stack.conversation_book` ALREADY
returns a `PrincipalBook` — wrapping it again hands a PrincipalBook where an Archiver is expected.

Put the operational warnings the fulfilment surfaced INTO the response text. A deploy that warns
"app.yaml sets no service_account" has nowhere else durable to say so.

## Pre-approved invites — one seat applies the projects and books (2026-12-01)

When the custodian invites someone, they decide up front what that person gets. The toolbox's `create_invite`
records it SEALED in the directory book at `/invites/<aa>/<invite id>.yobj` (`content.invites`): the person's
names and email, `projects[{project_id, role}]` (a `WHOAMI_ROLES` role each) and `books[{book_uuid, channel,
access: read|write}]`. The invite id is the intake link's `jti`; the link lasts at most 30 days.

When that person deposits through the link, the seat (`join_accept`) is the ONE request: its preview shows the
grants and who actually arrived, and approving it applies every grant in the same run (step 6e: `join_project`
per project, an ACL seat per book, each book's key sealed into Packet 2's keyring), then marks the invite used.
No `discover`, `join_project` or `grant_read`/`grant_write` afterwards. Rules the seat keeps:

- the invite is read AGAIN at 6e: revoked, edited, expired, or used by someone else in the meantime → nothing
  is granted and the seat records a follow-up;
- a deposit that was not the link's first use (`invite_first_use: false`) gets no grants;
- the escrow home, ch1, the request book, the directory book and any principal book are never granted through
  an invite (refused at `create_invite` and again at 6e);
- a re-run of the same joiner's seat re-applies the invite (idempotent) and re-seals the keys.

`list_invites` shows open / used / revoked / expired; `revoke_invite` closes an open one. Plan:
docs/preapproved-invites-plan.md.

## Prime directives

1. **NEVER auto-sign a fulfillment without a matching operator-authored `decision_policy` rule.** Every
   fulfillment is a signed extrinsic = an operator decision (directive 3a of the operator skill). The default
   is: present the EXACT call + params + which key signs + the on-chain effect, and get a yes, before
   submitting. The ONLY standing exception is a matching `decision_policy` rule (the policy gate below) — the
   rule IS the operator's signature-in-advance: a versioned, revocable, leashed yObj in the operator's OWN
   principal book at `policy/<aa>/<bb>/<uuid>.yobj`. No matching rule → prompt, every time.
2. **Only YOUR kinds.** Fulfil only the `kind`s your tier owns (table above). A request for a `kind` outside
   your set is not yours — skip it, don't reject it (rejecting is a judgement on a request you don't govern).
3. **Status is the audit trail.** Advance every request you touch: `in_progress` when you start, then `done`
   on success or `rejected` (with the reason in your session log) if you decline. `update_request_status`
   re-files at the same **date-sharded** leaf (`requests/<YYYY-MM>/<DD>/<uuid>.yobj`, keyed on the request's
   stable `created_at`) — the version trail there records the whole fulfillment. Pass the request's own
   `created_at` (you have it from `list_requests`) so the advance addresses the right shard; the leaf never
   moves, because the shard key is the creation date, not the advance time.
4. **Requester ≠ blanket trust.** A request only ASKS. You still judge it: is the requester entitled (an actant
   of your book)? Is the amount/target sane? whitelist/create for someone you don't recognise → reject +
   record why. You hold the authority; the request book is an inbox, not a command.
5. **Keys are sealed ONLY to a VERIFIED principal — else by the human.** For `create_book` / `grant_read` /
   `grant_write`, the steady-state key handoff is **`content.keydelivery`**: seal via `keygrants.add_grant`
   to the requester's `enc_key` IFF their principal VERIFIES (every controlled address co-signed), the
   requester is one of its verified addresses, and an enc_key is on file — the sealed grants yObj files into
   the book (cleartext + per-recipient sealed; only their enc-private opens it) and the request reaches
   `done`. ANY gate failure → DEFER: present the HUMAN-run `ops/seal-content-key.py` command (the genuine
   "a human should look" case — an unverified or out-of-band key). Onboarding (Packet 2) is ALWAYS the
   bootstrap/human path: a brand-new joiner has no verified principal yet. The guard was never "no
   automation" — it was "never seal to an UNVERIFIED key", now enforced cryptographically.

   > **⚠️ The delivered grants leaf must ALSO project to the MASTER index — or the guest still can't find
   > it.** `content.keydelivery` files the sealed `keygrants` leaf at `/keyring/<book>.yobj` in the
   > requester's principal book and anchors it on-chain. That is necessary but NOT sufficient: the guest's
   > `ops/collect-keys.py` resolves the leaf's kuri from the master index's `GET /books/{book}/list`, so if
   > your loop's `Stack` isn't wired to write THROUGH the master index, the leaf lands in the object store +
   > on-chain but the master index never learns its path — the guest gets "no grants leaf" for a key that was
   > delivered correctly. When you run this loop from a machine that is NOT the content node (an operator
   > laptop against a cloud deployment), set `MNEM_SHARED_INDEX_URL=https://index.<domain>` and build the
   > stack with `index_pusher=pusher_from_env(chain_sign=<custodian>.sign, address=<custodian>.ss58_address)`
   > (`content.index_sync`) so every delivery projects. If a delivery already diverged, backfill with
   > `ops/sync-index-projection.py push --index https://index.<domain> --book-uuid <the requester's principal
   > book> --channel <n>` (the grants leaf lives in the REQUESTER's principal book, so it's that book's
   > projection you push), then verify `GET /books/{book}/list?folder=/keyring` returns the leaf. Same master-
   > index write-through applies to `content.capdelivery` (the `capabilities/<book>.yobj` grant). This is the
   > canonical `one-master-index-per-channel` invariant — see the mnem-archivist-operator skill.

   The SAME invariant covers **`stream_capability`** (`content.capdelivery`): the thing sealed to the
   verified enc_key is a scoped, short-lived media-server **capability token** (not the content key),
   filed as a cleartext `stream_capability_grant` at `capabilities/<book>.yobj` in the REQUESTER's
   principal book — the token sealed inside, so the yObj serves openly. Two invariants stack on top: the
   deployment `INDEX_CAPABILITY_KEY` NEVER leaves the custodian process (only a minted, scoped, TTL-clamped
   token is delivered), and the token is minted ONLY after the on-chain ACL gate confirms the requester is
   an actant of the target book (re-checked at execution — never trusted from the request or a matched
   policy). No verified enc_key → the same DEFER to a seal task.

## The policy gate — allow once / always allow

Directive 1's only standing exception. The operator's consent lives as **`decision_policy` rules**
(`physical.policy`, `/ytypes/decision_policy/`) in the operator's OWN principal book at
`policy/<aa>/<bb>/<uuid>.yobj` — consent is operator-local law, never subnet-shared. A rule covers ONE
`kind` for ONE principal, and every standing rule is **leashed** (`max_uses` / `max_cumulative_amount` /
`valid_until`): a standing approval with a budget is an allowlist entry, not a blank check.

The judge step for each pending request in YOUR set:

1. Load the active rules: `list_policies(status="active")` (from YOUR principal book).
2. Resolve the requester's principal (`find_principal`) so co-controlled addresses count as ONE principal —
   a multi-key principal shouldn't re-prompt per key.
3. `match_policy(rules, request, today=<your clock>, requester_ids=<resolved ids>)`:
   - **allow hit** → fulfil, CITE the rule's kuri in your session log, then `consume_policy` + `file_policy`
     (re-files the SAME leaf — the rule's version trail is the consumption audit log).
   - **reject hit** → auto-reject, citing the rule. **Reject beats allow** when both match.
   - **miss** → prompt the operator: **allow once / always allow this principal for this kind / reject /
     always reject**. "Always" writes a rule via `build_policy` (leash it!) + `file_policy`, then proceeds.
4. **Non-delegable kinds NEVER match a rule** — `revoke_address`, `add_validator`, `decommission` are
   always-prompt regardless of preferences (blast-radius-asymmetric acts, the same reason some tools are
   never auto-approved); `decommissioned` is a report you tally, not a fulfilment — nothing to pre-approve.

Every policy-gated fulfilment leaves a **three-artifact audit chain**: the request (request book) + the rule
(principal book) + the extrinsic (chain).

## Role gate + relay routing — the request book as a HUB

Beside the per-kind policy gate sits the **app-role gate** (`/ytypes/app_role/` records in the custodian's
book, `app_roles/active/…`; `physical.app_role.roles_for` expands composition at check time). For a request
that targets an APP, resolve the required role by kind:

| kind (app-targeted) | required role |
|---|---|
| `deploy` (ship the anchored code head) | `deployer` |
| `pull_request` — review leg | `reviewer` |
| direct push / merge escalation | `committer` |
| `message` tagged with an app, code question | `code-editor` / `committer` |
| data/content issue | `data-editor` |

Then route on WHO holds it:
- **The custodian holds it (or the requester does)** → fulfil locally, exactly the existing flow.
- **A DIFFERENT operator holds it** → **RELAY**: `bootstrap.correspondence_delivery.RelayDeliverer(stack,
  cust, verify=…, origin_book=<request-book uuid>).try_deliver(request, target_address)` seals the request
  to the target's verified enc_key and files it PUBLIC at `/relay/<YYYY-MM>/<DD>/<uuid>.yobj` in THEIR
  principal book (the same one-readable-surface move as a correspondence response, pointed outward). On
  True, advance the ch4 leaf: `update_request_status(uuid, "routed", …, routed_to=<target>,
  routed_at=<now>)`. On False (no principal / no key / unverified) → defer to human, fulfil locally.
- **Nobody holds it** → the normal human prompt (a policy miss).

**The status machine**: `pending → routed(routed_to, routed_at) → answered → closed` (local fulfilment
stays `pending → in_progress → done|closed`). The TARGET answers **on this request book** (every operator
is seated here) referencing the origin uuid; record it with `respond_to_request(…, status="answered")` +
`file_request`, deliver the outcome to the ORIGINAL requester via `ResponseDeliverer`, then close. ONE book
stays the complete audit spine — every hop, both legs.

**Relay TTL — 48h**: a `routed` request with no referenced answer after ~48h bounces back — set it
`pending` again, nudge the target (a relay note in their book or out-of-band), and fulfil locally if
urgent. A silent relay target must never strand the requester; the custodian is ALWAYS the fallback
fulfiller.

**Walls unchanged**: roles ADD a gate, never bypass one — `NON_DELEGABLE_KINDS` still never auto-fulfil,
the auto-allowlist stays as-is, and a relay never carries a key or a secret (the sealed payload is the
request prose/params, delivery-sealed like correspondence — see Boundaries).

## The loop (one cycle)

**Two scopes, two cadences (arann arms both as separate schedules).**
- **`requests` (~1 min)** — the governance judgement: drain the spool, read pending, judge / present / advance, onboarding admissions, anything stuck `in_progress`/awaiting a seal (steps 0–4 below). Fast so a deferred ask isn't left sitting for a whole interval. Still prefers the `chain_watch` wake (~a block) where a watcher runs — the ~1-min timer is a floor, not a replacement.
- **`infra` (~30 min)** — `ops/self-update.sh` (pull `main`) FIRST, then SUPERVISION + INFRA HEALTH: the listener/processor endpoints, index/media/node reachability, host disk, node + chain liveness, and the master index's alarm gauges — `GET /acl/status` AND `GET /integrity/status` (the path→kuri refresh's data-loss alarms: `ok:false` = an anchored tree references bytes absent from the content store — SEV; file a `message` into your own ch4 request book naming the alarm rows, with YOUR key — the watcher raises alarms but holds no key, this loop is the filer; the mnem-arann skill's Infrastructure-health table has the full row). Heavier + slower — and **it alone owns the pull**, so the 1-min loop never `git pull`s (a pull can move `services/` and force a unit restart; not something you want every minute).

`all` (no scope) is the legacy single ~30-min cycle — everything below, in order. Run scoped in production; use `all` only where one combined loop is simpler than two.

**First — in the `infra` scope — pull `main`.** A resident loop goes stale otherwise: the repo advances (folded fixes to
the very ops/services this cycle runs) while a long-lived checkout keeps executing yesterday's code. So begin
each cycle with `ops/self-update.sh` (ff-only pull + re-point skill symlinks — safe, idempotent, refuses a
dirty/diverged tree, works offline). If the pull advanced anything under `services/` that the RESIDENT
processor/listener loaded at boot, restart those units (`ROOT=<workspace> ops/arann-install.sh`) so they run
the new code — a plain pull does NOT reload a running daemon. `arann-install.sh` now verifies each unit comes
back up and EXITS NON-ZERO if not (gh#129), so check its exit code instead of hand-running `launchctl list` /
`curl /healthz` after; a clean exit means both units are actually up. THEN run the cycle. (This also applies
when you RE-establish the loop after a stop: pull first, then schedule — never re-arm a stale checkout.)

**After the pull — apply pending operator schema migrations (`docs/migrations/`).** A pull can advance the
GLOBAL schema the deployment writes against; a leaf written under the old shape reads stale (or orphans its
data) until re-filed. This preflight is how a resident loop picks such upgrades up. Current one:
**operator `whoami` `applications[]` → `projects[]`** (whoami 2.0.0, yettagam YIP-0025) — read your public
`/whoami.yobj`; if it still carries `applications[]` and no `projects[]`, run the one-time,
**holding-preserving** re-file in [`docs/migrations/whoami-applications-to-projects.md`](../../docs/migrations/whoami-applications-to-projects.md)
(carry every `applications[{app_id,roles}]` into `projects[{project_id,roles}]` unchanged — a naive blank
re-file ORPHANS the roles). It is a seed-signed chain write to your principal book = an explicit operator
decision (directive 1 — never auto-sign). **Idempotent**: once the leaf has `projects[]`, skip. New
migrations are appended to `docs/migrations/` as the schema advances.

0. **Drain the ingest spool first — EVERY cycle, not once.** When your deployment accepts remote asks, a
   member's HTTP-filed request (`filer="request"` — the remote surface above) sits in the SPOOL until a
   drain files it — `ops/ingest.py drain --book-uuid <req book> --channel <req channel> --spool <dir>`.
   **This is the #1 way an attended loop silently fails: a loop that only `list_requests` (reads the
   anchored book) NEVER sees a spooled request — it looks empty while a real ask waits.** (mummai-archives,
   2026-07-08: a member's `new_project` sat pending-in-spool for ~an hour because the attended loop skipped
   step 0 and only read the book — the operator had to notice.) So the drain is the FIRST action of the
   `requests` cycle, on the SAME cadence as the read; a no-envelope drain is a cheap no-op, so run it
   unconditionally.
   > **CLOUD deployment ⇒ the spool is on the CONTENT NODE, not this machine — pull + drain with LOCAL
   > keys.** The index writes the spool to `INDEX_INGEST_SPOOL_DIR` on the content node; your custodian keys
   > live on your laptop. Use **`ops/drain-remote-spool.sh <host> <project> <zone> <remote-spool> <book>
   > <channel>`** (pull pending → drain+sign locally → push settled `done`/`failed` back → clear exactly the
   > settled pending remotely) so keys never leave your machine and the member's poll answers truthfully.
   > A read-only loop against the *book* is not a substitute — the bytes are on the node until you drain.
   The drain is **book-scoped**: one deployment spool mixes envelopes for EVERY book that accepts ingress
   (sudo ch2 + each custodian ch4 + app data books), so `drain` files ONLY the envelopes tagged for
   `--book-uuid` and leaves the rest pending for their own book's drain — draining each book's spool
   is safe even when several books share the one spool dir. (Pre-tagging legacy envelopes carry no
   `book_uuid` and drain under any book; `--all` drops the scope for migration.)
   A failed envelope settles to the spool's `failed/` with the reason — surface those too (a member's
   rejected ask deserves an answer).
1. **Read your pending requests.** `inventory = stack.conversation_book(<your req-book uuid>, <your req
   channel>)` (opened with that book's key from your keyring); `inventory.list_requests(status="pending")` →
   the asks you haven't acted on, oldest-first. **Carry a cursor across cycles** — keep the last request you
   fully handled (its `uuid` + `created_at`) and next cycle call `list_requests(status="pending",
   after=<last uuid>, after_date=<last created_at>)`. Because requests are date-sharded, passing BOTH prunes
   every earlier date shard *without decrypting it* — resume is O(new records), so a book with thousands of
   old (done) requests stays cheap to poll. (Pass both; `after` alone can't prune.)
2. **For each pending request** whose `kind` is in YOUR set (pass its `created_at` to every status advance —
   it addresses the request's date shard):
   a. `update_request_status(<uuid>, "in_progress", created_at=<req["created_at"]>, signer=<your key>, committed_at=…)`.
   b. **Judge it** (directive 4). If you decline: `update_request_status(<uuid>, "rejected", created_at=<req["created_at"]>, …)`
      and record the reason in your session log; move on.
   c. **Run the policy gate** (section above): `list_policies(status="active")` → resolve the requester's
      principal → `match_policy`. An allow hit pre-approves step d (cite the rule's kuri, `consume_policy` +
      re-file); a reject hit → `update_request_status(<uuid>, "rejected", …)` citing the rule; a miss →
      prompt the operator (allow once / always allow / reject / always reject — "always" writes a leashed
      rule via `build_policy` + `file_policy` first). Non-delegable kinds skip the gate — always prompt.
   d. **Present the exact extrinsic for approval** (directive 1) — the call from the table, its params, the
      signer, the effect. On the operator's yes — or the cited allow rule from step c — submit it (the
      operator skill / chain client does the signing). For `create_book`, that's `grant_on_book(...)` + then
      hand the operator the `ops/seal-content-key.py` command for the new book + `register_encryption_key`.
      For `grant_read`/`grant_write`, `grant_on_book(<book channel>, requester, tier="reader"/"writer")` on
      the EXISTING book (`target` = its book_uuid) + the seal command for that book's key.
   e. On success: `update_request_status(<uuid>, "done", created_at=<req["created_at"]>, …)`.
3. **Skip** any request whose `kind` is outside your set (directive 2) and any still `in_progress` from a
   half-finished prior cycle you haven't resolved (resume it deliberately).
4. **Log your session.** File this cycle's transcript into your OWN conversation book (`file_conversation`) —
   which requests you saw, what you approved/rejected and why — so the trail is auditable beyond the on-chain
   status.

Then the loop waits for the NEXT cycle. How it is woken depends on posture:
- **Attended / poll-only (the default): a `loop_interval` timer on Sonnet** — `/loop 1m … scope=requests` +
  `/loop 30m … scope=infra`, NO watcher/processor daemons. The 1-min poll subsumes the fast path, and your
  cursor (step 1) makes a no-new-requests wake a cheap no-op (one chain-root read, not a full cycle), so the
  old "mostly wakes to find nothing" cost is gone. **Sonnet** because the dangerous acts are code-gated (the
  policy gate + `NON_DELEGABLE_KINDS` wall + the human seal), not model-gated — the loop's model isn't the
  security boundary.
- **Unattended / resident: `trigger="chain_watch"`** — the watcher daemon fires a cycle when your request
  book's root actually changes (section below), dropping latency from the poll (~1 min) to ~a block (~6 s).
  The reboot-durable, low-latency upgrade — not the default.

## Anchoring safety — rebase to the chain root before file + anchor

Every `file_request` / `update_request_status` ends in `anchor()`, which does a compare-and-swap: it reads
the channel's current `channel_custodian_metadata` root as `from_root` and swaps it to the new root. **The
commit-thread lock SERIALIZES anchors but does NOT protect against a stale base.** If a writer's in-memory
`from_root` LAGS the current chain root (e.g. it resumed from a local index projection that a concurrent
cross-process writer's anchor has since left behind), it cascades a new root off that stale base and its CAS
`from_kuri` looks correct — so the swap SUCCEEDS and **silently clobbers the intervening writes** (the "root
corruption / lost write" incident: a request settled `done` in the spool but absent from the channel's chain
root). The stale-base hazard applies UNCHANGED on a v5 commit+root-only channel — CAS semantics are
identical there (only the lock disappears); the rebase-then-pin discipline below is still the defense.

- **Always rebase to the CURRENT chain root immediately before you file + anchor — and PIN the anchor's
  CAS base to the root you rebased to.** Read `mnembook.channel_custodian_metadata(channel_id)` and
  `load()` that root (a `PrincipalBook` exposes this as `refresh()`; the drain in `ops/ingest.py` does the
  analogous rebase on its `TreeBook` and threads the returned base into `anchor_book(from_root=…)`). Fall
  back to the local projection ONLY when the chain read returns None. Rebasing alone is NOT enough: an
  anchor whose base is read at ANCHOR time (`from_root=None`) can never HALT, so a writer landing inside
  your rebase→file→anchor window is silently clobbered — pinned, it HALTs and you retry on the fresh root
  (`Stack.anchor_with_rebase` is the reusable loop; full audit: docs/anchor-concurrency-audit.md).
- **No lost commits under same-channel contention (audited).** The loop's own guards make the
  rebase-then-pin discipline complete end-to-end: the **cursor NEVER advances past the first
  not-yet-finalized request** — a failed/deferred fulfil (and everything after) is retried next cycle,
  rebased — and the cursor tracks the **finalized** head (not merely anchored), so a reorg re-does
  cleanly and retries are idempotent (content-addressed kuris + idempotent status advance). A raced
  writer surfaces `ChannelCustodianMetadataMismatch` (retryable, never a clobber). **Different channels
  never serialize** (per-channel CAS + per-channel refresh; the only global table is the ACL snapshot).
  So contention → defer + rebase, never drop. The **custodian cloud session**, when it becomes a writer
  (post-cutover), inherits the same via `Stack.commit` + its at-least-once wake / idempotent re-judge.
- **Orchestration requests must carry `params` through the ingress.** A `deploy_service` / `expose_service`
  / `stop_service` ask depends on `params` (`{subdomain, service_kind, ingress, book_uuid, …}`). The remote
  ingress rebuilds the yObj server-side via `build_request` — it MUST thread `params` through (it does now),
  and `update_request_status` preserves `params` across every status advance. A request that arrived with
  `params=None` is un-actionable — treat it as a symptom of a dropped-at-ingress bug, not a valid ask.

## Running resident — the chain-watch trigger (the low-latency, unattended upgrade)

A request book's root (`custodian_metadata`) moves on EVERY `file_request` — filing ends in `anchor()` —
so a root change on your request-book channel is a sufficient "new request" signal. The **watcher daemon**
(`ops/watch-channels.py`, core `bootstrap.watcher`) exploits that: ONE process per machine holds ONE
storage subscription over every listed channel and runs the matching hook when a root changes.

- **Register for it:** your agent record carries `trigger="chain_watch"` + `reads_channels=[<your
  request-book channel>]` (`build_agent`) — and, generalized, ANY channel→hook wiring is a
  **`watch_subscription` yObj in the custodian's OWN principal book** (`physical/subscriptions.py`;
  `define_subscription_type` / `file_subscription` / `list_subscriptions` — a webhook URL or a command
  argv per channel, HMAC key as a custody-pointer env name). The watchlist file the daemon reads is a
  PROJECTION of both (`ops/regen-watchlist.py` — agents ∪ subscriptions); regenerate it when either
  changes. **Adding a channel is a book record + a regen, never a new daemon or timer.** Design:
  `docs/chain-webhooks-plan.md`.
- **What you gain:** wake-up latency drops from the poll interval (up to 15m) to ~a block (~6s), and idle
  cost drops to one open websocket — no more N loops each waking to find nothing.
- **The three-layer pipeline (when the local PROCESSOR runs — docs/onboarding-plan.md):** the watcher's
  ch4 webhook wakes **`services/autoapprover`** (local, the custodian's real keys), which fulfils policy
  ALLOW hits headless (books auto-deliver keys per directive 5) and DEFERS everything else — leaving it
  `pending`. THIS skill then runs as the **intelligence tier, split by scope**: the **`requests` loop (~1 min)** takes the deferred/complex asks, the
  onboarding admissions from the public inbox's chI (`ops/onboarding.py` — admit decisions are NEVER
  auto), and anything stuck `in_progress`/awaiting a seal; the **`infra` loop (~30 min)** does SUPERVISION (the listener + processor endpoints
  up, index/media/node reachable) + infra health. Without a processor, one `all`-scope loop handles everything, as below.
- **Robustness is compare-roots, not the push:** the daemon keeps a durable per-channel watermark (the last
  root it fired for), does a catch-up poll at startup + after every reconnect + on an hourly heartbeat, and
  fires **at-least-once** — a dropped websocket or crash can delay your cycle, never lose it. Duplicate
  fires are cheap for THIS loop by design: your cursor (loop step 1) makes a no-new-requests cycle a no-op.
  Rapid anchors coalesce (one hook in flight per channel, latest root wins).

**Dedicate a machine, run a local node.** A subscription makes the RPC connection the one load-bearing
dependency — so don't lease it from someone else:

- **Sudo** already runs the chain: point the watcher at your OWN node's loopback (`--rpc
  ws://127.0.0.1:9944`), never at the public gateway.
- **A custodian** (often a separate party with no chain infra) should dedicate one always-on machine — a
  Mac mini / small Linux box is plenty — running a **pruned full node in non-validator mode** + the watcher
  + the hook-spawned request-loop sessions, all local. The node stays synced over p2p regardless of any
  remote RPC's health, and you stop *trusting* a remote endpoint's answers about the state you govern:
  your node verified the roots via consensus. Extrinsic submission also leaves through your own node into
  gossip. Node build/run mechanics: the **metarium-chain-deployment** skill.
- **Remote RPC is fallback, not primary:** `--rpc` is an ordered list — loopback first, gateway last; every
  (re)connect walks it from the top, so a restarting local node degrades you to the gateway and recovers
  automatically.
- **Key custody does NOT move because the machine is always-on.** The watcher only detects and WAKES this
  loop; directive 1 (never auto-sign without a matching `decision_policy` rule) is unchanged. An always-on
  box is no reason to keep a hot sudo/custodian key on it — the signing key's custody rules are independent
  of where the watcher runs.

## Boundaries (what NOT to do)

- Never auto-sign a fulfillment without a matching operator-authored `decision_policy` rule (the policy gate);
  never policy-match a non-delegable kind (`revoke_address` / `add_validator` / `decommission` / `decommissioned`
  / `reset_book` / `retire_domain`) — always prompt. This is an enforced wall (`physical.policy.NON_DELEGABLE_KINDS`):
  `build_policy` refuses to author such a rule AND `match_policy` returns nothing for one, so `decide()` force-ROUTEs
  even under a hand-built allow-rule — it does not rest on the executor's `SUPPORTED_KINDS` omission alone.
- Never fulfil a `kind` outside your tier's set; never `sudo forceSetBalance` for `grant_balance` (that MINTS —
  use `transfer_keep_alive`).
- Never seal a content key to an UNVERIFIED key — auto-delivery is `content.keydelivery` ONLY (principal
  verifies + requester is a verified member + enc_key on file, directive 5); any gate failure and the
  onboarding bootstrap are the human-run `seal-content-key.py`.
- Never leave a request you acted on without a final status — a stuck `in_progress` is an audit gap.
- Never accept a `book_summary` card without the chain check that `summarized_by` is an actant of the described
  book's channel; never consume (`consume_policy`) a reject rule — rejecting costs nothing.
