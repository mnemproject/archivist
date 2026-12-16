# kilai pull requests — PR → review → merge on a code book

> **Status: DESIGN (2026-08-22), not built beyond the pieces named as shipped below.** The design of record
> for making a change to an on-chain code book ride the same loop a git repo rides in `mnem-build-loop`: a
> contributor proposes, a reviewer (human or agent gate) reviews the delta, a merger lands it on `main` with
> the book's CAS. Companion to `docs/kilai-git-protocol.md` (the protocol), `docs/kilai-treebook-design.md`
> (slice C, which sketched this), and `docs/kilai-actions-deployer-design.md` (which consumes it).
>
> **The headline finding of the census below: this is not a greenfield build.** The record kind, the numbered
> per-book queue, the collision-safe number allocation, the read/advance API, the keyless diff, the merge
> anchor, and the always-human-gated wall are all SHIPPED and test-pinned end to end. What is missing is
> almost entirely **reachability**: nothing in production files a PR, no command reads the queue, and the
> console that appears to browse PRs is a shell wired to an empty list. The procedure is even written down
> correctly in three skills — which is how the gap survived being read.

---

## 1. The census — registered vs reachable

Every row was verified in a tree confirmed to descend from `origin/main` (`git merge-base --is-ancestor
origin/main HEAD` passes at 68a8244), and the mnem-cloud rows in its **main checkout**, not a worktree. That
check is a precondition, not a formality: this doc's companion records a whole section written from a stale
checkout that concluded a live security wall did not exist — *an absence is only evidence if the tree is
current.* Grep invocations are given so each row is re-checkable; the distinction that matters is
**REGISTERED** (the symbol exists, tests drive it) vs **REACHABLE** (a non-test, non-loadtest call path a
deployed service or an operator CLI actually takes).

### 1.1 Shipped AND reachable

| capability | where | verdict |
|---|---|---|
| `pull_request` in `REQUEST_KINDS` | `services/physical/physical/requests.py:231` | REGISTERED |
| PR record schema (`REQUEST_LOCAL_TYPE`, `params` free-form at `:428`) | `requests.py:366-430` | REGISTERED |
| numbered per-book queue paths | `requests.py:1253` (`pr_prefix`), `:1262` (`pr_shard_path`), `:1272` (`next_pr_number`) | REGISTERED |
| kind-aware path router (PR → queue, everything else → date shard) | `requests.py:1282-1303` (`derive_request_path`) | REACHABLE (every `file_request`) |
| **collision-safe N allocation** — refresh to live root, derive N, anchor PINNED, retry on CAS mismatch, raise on exhaustion | `inventory.py:2118-2158` (inside `file_request`) | REACHABLE |
| `list_pull_requests` / `update_pull_request_status` | `inventory.py:2312`, `:2331` | REGISTERED ONLY (§1.3) |
| keyless two-refish diff | `content/gitbook.py:486` (`diff`) → `content/treediff.py:68` (`diff_trees`) | REACHABLE (used by `anchor_book`, `vcs_commit` tool, kilai push changelog) |
| **refish resolution accepts a BARE COMMIT KURI, store-direct** | `gitbook.py:71-77` — `read_commit(store, refish)` does not go through the root | REACHABLE — this is what makes an *unreferenced* proposal reviewable (§3) |
| `checkout(refish, dest)` — materialize any refish to a real directory | `content/kilai.py:388` | REACHABLE (`ops/kilai.py checkout`) |
| merge anchor, FF or 3-way, pinned base | `services/bootstrap/bootstrap/stack.py` `vcs_merge` → `anchor_book` (`:1973`, CAS at `:2021`/`:2078`) | REACHABLE |
| reconcile-by-merge on a moved origin (never rebase) | `kilai.py:641-655`, `_merge_origin` at `:705` | REACHABLE (`ops/kilai.py push`) |
| operator-approval seam | `mnembook/client.py:177` (`present_decision`), `:199` (`approved_set`); called at `stack.py:2644`, `:2695` | REACHABLE |
| **always-human-gated wall** — `pull_request` ∉ `SUPPORTED_KINDS` | `services/autoapprover/autoapprover/execute.py` (`SUPPORTED_KINDS = {grant_balance, create_book, grant_read, grant_write, stream_capability}`) | REACHABLE — the executor cannot execute the kind, policy rule or not |
| the whole lifecycle, end to end, over the chain double | `tests/test_pull_request_governance.py` — branch → file PR #1 → `list_pull_requests` → `diff` → `vcs_merge` → `done`, asserting main advanced, content readable, chain root moved | TEST-PINNED |

The test is worth reading before building anything: it is the executable specification of the flow, and it
passes today — verified, not assumed:

```bash
/opt/homebrew/bin/python3.11 -m pytest tests/test_pull_request_governance.py tests/test_nonactant_ingress.py -q
# 7 passed in 0.73s
```

(On this machine `pytest` is installed only under `python3.11` — `python3`, `python3.12` and `python3.14` all
lack it, which is worth knowing before reading a `ModuleNotFoundError` as a broken suite.)

**The protocol works. Nobody can reach it.**

### 1.2 The filing gap (the load-bearing finding)

```
grep -rn "pull_request" ops/kilai.py ops/file-request-kilai.py
```

- `ops/kilai.py:344` prints a `contended` push result with the comment *"the branch tip a `contended` PR
  points at"* — and exits 1. **It files nothing.**
- `ops/file-request-kilai.py:113` and `:131` **refuse** to file a `pull_request`, with the message
  *"pull_request is filed by kilai's push-conflict flow into the per-book numbered queue"*.

So the CLI that files requests says PRs are filed by the push flow; the push flow says a PR is what the
printed commit kuri is *for*. `KilaiLocal.push` (`kilai.py:698`) returns `PushResult("contended", …)` and
`PushResult("conflicts", …, merge_state_path=…)` — honest outcome reporting, no filing. **A contended or
conflicted push therefore produces no PR at all**, and the operator is left holding a commit kuri with no
documented next command. Both `ops/kilai.py` branches are alike here: shallow (`:322-338`) and full
(`:339-348`) each only print and `return 1`.

And the claim is made *inside the function that does not do it*: `push`'s own docstring at `kilai.py:601`
says `on_contention="pr"` will "**file a `pull_request` (kind `"contended"`)** rather than keep contending."
A parameter named for an act, validated against a vocabulary (`on_contention must be pr|retry`), documented
as performing it — and the `"pr"` branch just returns a different status string. This is the
statement-standing-in-for-the-work shape the build loop keeps catching, and it is why PR B's diff must be
read against `kilai.py:601` and `:698` together, not against the docstring alone.

```
grep -rn "list_pull_requests\|update_pull_request_status" --include="*.py" . | grep -v "/tests/\|test_"
```

Non-test hits: `ops/live-loadtest-<tenant>.py:610-621` and the definitions themselves. No other **code** —
not `custodian_toolbox`, not mnem-cloud (zero hits there, including non-`_deploy` source).

**The skills are a different story, and the correction matters.** An earlier draft of this section said "not
any skill", which is false: `skills/mnem-request-loop/SKILL.md:76` carries a complete and *correct* merger
procedure for the kind — it names the queue path, says to read it via `list_pull_requests(target_book=…)`
"**NOT** the dated `list_requests` cursor lane", advances via `update_pull_request_status`, lists the three
filing triggers (conflict, no write-actant, contention), and spells out review → merge → advance with the
human gate. `:312` even assigns the review leg to a `reviewer` agent. The contributor side is documented too
(`skills/mnem-kilai/SKILL.md:158`, `:206`, `:217`; `skills/mnem-operator/SKILL.md:456`, `:475`).

So the honest finding is sharper than "nobody knows about it": **the procedure is written down accurately, in
prose, and there is no command that performs it.** The request loop is a skill-driven agent loop, so its
"reader" is an agent following that text — which can call the library, but has no CLI, no toolbox tool, and
no console affordance to reach. That also softens §1.2's framing of the circle: three skills name the push
side as the filer, and the push code simply does not file. The gap is a missing mechanism, not a missing
instruction — which is why PRs B, C and E are mechanism and F is only the recipe.

And `list_requests` (`inventory.py:2178-2186`) **deliberately excludes** `/pull-requests/` paths from its
walk, because their paths do not carry the `(date, uuid)` key its cursor prunes on:

> the merger reads them via `list_pull_requests`, the dedicated, number-ordered lane.

That exclusion is correct, and every consumer of *that function* is blind to PRs by construction: the
autoapprover processor (`processor.py:122`) is a genuine blind consumer.

**The console is NOT one of them, and the reason is worth knowing.** mnem-cloud never calls
`physical.inventory.list_requests`; it has its own content-plane reader,
`custodian_session/request_reader.py:164` `iter_leaves`, which enumerates **any** folder child of
`/requests/` as a "month" and that folder's folder children as "days". So
`/requests/<book_uuid>/pull-requests/<N>.yobj` *is* yielded (month=`<book_uuid>`, day=`pull-requests`),
`walk_requests` projects it with no path-shape filter, and a filed PR **does** appear as an Inbox row with
the `requestCopy.ts:78` copy. Not by design — by the reader being shape-agnostic.

**Which exposes a real truncation bug, and it is not hypothetical.** That walk sorts the "months"
descending and prunes with `if cur_ym and ym < cur_ym: break` (`:181`) — a lexical compare of a folder name
against a `YYYY-MM` cursor. A book-uuid folder is not a month. A uuid beginning `0` or `1` sorts *below*
`2026-…` in that descending order, so the compare fires and **`break` abandons the rest of the walk** —
silently dropping every older request from there down, PRs and ordinary requests alike. A uuid beginning
`a`–`f` or `2`–`9` sorts above and is harmless, which is exactly why this would survive testing. This is
the same family as the Inbox pagination bug already fixed once in this console, and it belongs to the
mnem-cloud half of the plan (§11 PR I) rather than to this design.

**And the generic decision path's only gate is client-side, which is the part that matters for §8.2.**
`requests_backend.decide_request` (`:224`) resolves a row by uuid, checks `status == "pending"`, calls
`require_decider`, advances to `in_progress` and **records an approval** — with no `kind` check anywhere.
Two things stop a human reaching it today, and neither is a server-side rule about PRs. The one a person
meets is a **frontend allowlist**: `RequestDetail.tsx:148` computes `isDeterministic(req.kind)` against
`DETERMINISTIC_KINDS` (`lib/roles.ts:45-53` — `create_book`, `join_project`, `new_project`,
`connect_book`, `expose_service`, `attach_apex`, `link_domain`; `create_namespace`, added in NS1a, joins it in NS3), and a kind outside it takes the `:328-338`
arm, which renders a note and **no Approve/Reject controls at all**. Behind that,
`request_projection.py:333` raises 503 — and it fires *before* `record_approval`, so nothing is written
anywhere.

**That 503 is a scheduled placeholder, which sharpens the deadline rather than softening the finding.**
`request_projection.py:282-283` says so outright: *"put() is the WRITE path — gated off until signing lands
(acme cutover)."* So the second blunt is due to be removed on a named event, by someone working on
signing and not on PR governance. The server-side gate has to exist BEFORE that cutover, not eventually.

So the honest statement is not "a PR can be approved with no diff shown" but something more useful: **the
generic `/decision` lane has a client-side gate and no server half.** `roles.ts:31-34` says outright that
deterministic kinds go to `/{approve,reject}` and "NOT the generic /decision broker path" — so
`decide_request` *is* the non-deterministic lane, and a decider calling the API directly still reaches it.
PR I therefore owes the **server half of a gate that already exists** in the UI, not the closing of a live
hole; and `RequestDetail.tsx:328-338` — the arm that already says "the custodian's arann loop handles it" —
is exactly where item 7's link-out belongs, rather than a new `kind ===` branch.

**The skill documents the missing mechanism as though it were built**, which is how the gap survived:

```
grep -n "pull_request" skills/mnem-kilai/SKILL.md
```

- `:16` — "a conflicted push **becomes** a pull_request in the request book" (present tense, asserting
  automatic behaviour).
- `:158` — "held by another → after a bounded retry (~1 block), **file a `pull_request` (`contended`)**",
  and `:160` calls opting out "the **auto-PR**".
- `:185` — under *kilai owns the mechanism*: "the deferred `pull_request` on conflict".
- `:150`, `:206`, `:217` — instruct the operator to "attach it to a `pull_request`" / "file a `pull_request`
  in the target book's request book" with **no command given**, and the only filing CLI refuses.

So the skill assigns ownership of the auto-PR to kilai, kilai returns an outcome string, and the operator is
told to do by hand the thing the other CLI declines. Anyone reading the skill would reasonably conclude the
flow works. PR B makes the skill's present tense true; PR C gives `:217` a command to name. (Minor drift to
fix in the same pass: `:204` lists the push result kinds as `fast_forward | merged | conflicts |
halted_exhausted`, omitting `contended` and `up_to_date`, which the code returns.)

### 1.3 Registered, not reachable

| piece | where | why it does not run |
|---|---|---|
| `stage_contribution` — the non-actant bundle lane (stage bytes to remote, file the PR) | `services/physical/physical/contribution.py:50`, files the PR at `:85` | **zero importers** outside its own tests (`grep -rn "contribution" --include="*.py" services ops \| grep -i import` → empty) |
| `list_pull_requests` / `update_pull_request_status` | `inventory.py:2312`, `:2331` | only the load-test and the governance test call them |
| a `pull_request` fulfilment handler | — | none exists, by design (human-gated); but nothing presents it to a human either |
| a `vcs_diff` toolbox tool | — | the toolbox has `vcs_refs`, `vcs_log`, `vcs_commit`, `vcs_tree`, `vcs_blob` and **no diff tool and no PR tool** (`grep -rn '@tool("' services/custodian-toolbox/custodian_toolbox/tools/*.py`) |

### 1.4 The console has the shell and nothing behind it

Verified in `~/Projects/mnem-cloud` (main checkout, not a worktree). The custodian console looks like it
already does PRs — and does not.

**What exists:** a `prs` tab on the book page (`services/web/frontend/src/routes/Books.tsx:26,518`) with a
`Prs` component that lists numbered PRs and renders Merge/Reject buttons (`:428-492`); a `PullRequest`
contract model (`packages/contracts/src/mnem_contracts/gateway.py:409-416`); the routes
`GET /v1/books/{book}/prs` (`:994`), `POST /v1/books/{book}/prs/{number}/decision` (`:1002`), and
`GET /v1/books/{book}/vcs/diff` (`:960`); and a `decide_pr` backend that correctly gates on
`_require_decider` with idempotency-key replay (`services/custodian-gateway/.../backend.py:189-209`).

**What it does in production:**

```
grep -rn "ToolboxVcs(" --include="*.py" services | grep -v _deploy | grep -v test
# → services/custodian-session/src/custodian_session/session_app.py:185
#   vcs = ToolboxVcs(_vcs_call, resolve_channel=channel_resolver(books))
```

`prs_delegate` is **not passed**. And the provider degrades silently on exactly that:

```python
# custodian-session/src/custodian_session/vcs_provider.py:227-233
def prs(self, book): return self._prs.prs(book) if self._prs is not None else []
def set_pr_status(...):
    if self._prs is None:
        raise HTTPException(status_code=501, detail="no pull-request backing is wired")
```

So **`GET /prs` returns `[]` unconditionally in the live console** — the PR tab renders "none" forever, even
with PRs filed in the request book — and a Merge click 404s before it can reach that 501, because the lookup
runs against the empty list. The only implementation that returns real rows is
`custodian_gateway/providers.py:228`, whose own docstring says it "is for TESTS and COLD BUILDS. The real
provider is `custodian_session.vcs_provider.ToolboxVcs`" (`:174`). The tests pass; the feature is a shell.

**And the diff endpoint is wrong for reviewing a branch.** `ToolboxVcs.diff` (`vcs_provider.py:216-225`)
ignores `from_ref` entirely: it resolves `to_ref` to its head commit, asks `vcs_commit` for that commit's
detail, and returns **that one commit's changes vs its parent**, labelled `from_ref → to_ref`. For a
three-commit feature branch the console would show the tip commit's delta and present it as the branch diff.
The toolbox has no diff tool to delegate to (§1.3), which is why it was derived this way — but a reviewer
reading that panel is being shown something other than what they would be merging.

This is the memory-recorded class exactly: declared, typed, mutation-tested, and no live call path. It is
also why PR E (a real `vcs_diff` tool) has to land before PR H, not alongside it.

### 1.5 The governance footgun to close first

`pull_request` is **absent from `NON_DELEGABLE_KINDS`** (`physical/policy.py`: `("revoke_address",
"add_validator", "decommission", "decommissioned", "reset_book", "retire_domain", "connect_book",
"discover")`) and **absent from `SUPPORTED_KINDS`**. The `decision_policy` type derives its `kind` enum as
`[k for k in REQUEST_KINDS if k not in NON_DELEGABLE_KINDS]` — so `pull_request` is in it.

Consequence: **an operator can author, validate, and file an auto-merge `decision_policy` rule for
`pull_request`, and it will silently never fire.** The executor cannot execute the kind, so the rule matches
nothing and reports nothing. That is worse than either honest answer. Fix it in PR A (§10) before anything
else: either the kind is genuinely non-delegable, or the executor learns it under the two-key gate of §8.

---

## 2. What a PR is — the one-sentence answer

**A PR is not a new object. It is a pointer record — the existing `pull_request` request yObj in the target
book's numbered queue — naming a proposal tip that already exists, durably and content-addressed, in the
target book's own store.**

Not a staged delta (`ActionLog` is a *transport* for a shallow push, not a proposal — it is client-local
JSON with no book identity); not a new commit type; not a satellite channel by default. The proposal's bytes,
snapshot leaves, vtree folders, and `vcs_commit` yObjs are already where a merger needs them. The record adds
the one fact none of them carry: *someone is asking for this to become main.*

### 2.1 The store IS the staging area

Answering the question directly: yes — with one named hazard that must be respected, not assumed away.

Pushed blobs are content-addressed and immutable, and the deliberate removal path is deaccession:
audited, custodian-only (`ops/depublish.py`). So an unreferenced `vcs_commit` and its closure survive, and
— the decisive detail — are **reviewable without being referenced**, because `resolve_tree` reads a bare
commit kuri store-direct (`gitbook.py:77`) rather than through the anchored root, and every structural yObj
is cleartext so the walk is keyless. That is what makes lane B work at all.

**But a reachability GC exists.** `content/push.py:132`:

```python
def sweep_orphans(store, anchored_roots, candidates, *, protect=()) -> list[str]:
    """Reachability GC: delete any `candidate` kuri NOT reachable from an anchored root …
    `candidates` is the explicit set to consider (e.g. recently staged kuris) …"""
```

Read that docstring against lane B: *"a pushed fragment for a root that was never anchored"* is precisely
what a lane-B proposal IS. It really deletes (`store.delete(k)`, `:142-143`) and is test-pinned to do so
(`services/content/tests/test_push.py:105`). It is **REGISTERED, not reachable** — zero non-test callers
(`grep -rn "sweep_orphans" --include="*.py" .` outside tests hits only `push.py` itself) — so today the
staging area is in fact safe. The protocol spec §8's line about `sweep_orphans` collecting rejected bundles
describes built code, not a promise. (The GC *concept* is live elsewhere too: `content/app_session.py:24`
and `:73` speak of an "orphan-GC grace" window, so this is a posture the codebase already reasons in, not a
dormant curiosity.)

**The hazard, stated plainly because it is a trap laid for a future PR.** This GC's reachability roots are
the **code book's** anchored roots. A PR record lives in the **request book**. A lane-B proposal tip is
therefore *invisible to the walk that decides what to keep* — and `candidates` is documented as "recently
staged kuris", which is precisely what a lane-B push produces. **Anyone who wires this GC with the obvious
candidate set deletes exactly the tips that open PRs point at**, producing the "attested pointer into
nothing" §2.2 forbids, silently, for every PR still awaiting review.

So the rule for whoever wires it: **`protect` must include every open PR's `to_commit_kuri` closure**, read
from the request book's queue — or the roots must span both books. PR D owns this in its security pass. Until
then the safety is an accident of the GC having no caller, which is not a property to build on.

With that respected, the honest git analogue holds: **a rejected PR costs nothing but disk.**

### 2.2 The prerequisite invariant: file-after-push

**The bytes must be durable in the merger's store BEFORE the PR record is filed.** A PR naming a kuri the
merger cannot resolve is worse than no PR: it is an attested pointer into nothing, and the merger's diff
fails with a store miss they cannot distinguish from corruption.

This is not a new rule — it is `push-before-anchor`, already the invariant in `kilai.py:657-669` (sync the
closure OUT, *then* anchor) and in `CachingProxyBackend` (writes go through to origin first, then cache).
The PR flow inherits it verbatim, and it is what makes lane B (§3) possible at all.

### 2.3 Three lanes, one record shape

| lane | who | what moves | tip lives in | `params` |
|---|---|---|---|---|
| **A — branch** (default) | actant contributor | the repo book's root flips to carry the branch ref + commits; **`main`'s ref is untouched** | the anchored tree | `branch`, `to_commit_kuri`, `base_commit_kuri` |
| **B — bundle** | non-actant contributor | **no root flip** — blobs/leaves/vtrees/commits written through to origin's store only | origin's store, unreferenced | `to_commit_kuri`, `base_commit_kuri`, `to_root_kuri?` |
| **C — contended** | actant whose push lost the lock or conflicted | nothing on origin; the fork holds the tip | the fork, plus whatever the push already synced out | `branch`, `to_commit_kuri`, `base_commit_kuri`, `merge_state_path?`, `reason: contended\|conflicted` |

Lane A is the recommended default for a code book with seated contributors — it reuses kilai branches and
the non-FF lease guard, and the proposal is chain-attested the moment it is pushed. Lane B is the
third-party lane and the reason this design exists (`docs/kilai-git-protocol.md` §8's "non-actant
contribution = bundle + request"). Lane C is what `KilaiLocal.push` already produces and currently drops on
the floor (§1.2).

Lane C carries one wrinkle worth stating: for a contended push the tip may be in the *fork's* store only. The
filing step must therefore run the same closure sync-out the push does before filing — which is why filing
belongs in `push`, next to the sync, and not in a separate CLI the operator runs afterwards.

**The escalation lane stays available and stays out of v1.** The protocol spec's PR-channel (a satellite
channel where the contributor is the sole actant, archived at close) is the hard-ACL answer for a repo where
convention-grade protection is not enough. It composes with everything here — the PR record is identical —
and it is deliberately not built in v1.

---

## 3. Record shapes

### 3.1 The PR record (existing type, no schema change)

Filed at `/requests/<target_book>/pull-requests/<N>.yobj`; `ytype: /ytypes/request/`, book-local in the
request book. Fields from `REQUEST_LOCAL_TYPE`; only `params`/`result` are PR-specific, and `params` is
already free-form, so **no yType version bump and no YIP.**

```jsonc
{
  "kind": "pull_request",
  "target": "<repo book_uuid>",          // the code book, not the request book
  "requester": "<contributor ss58>",     // the authenticated filer, never self-declared
  "status": "pending",                   // the governance lifecycle (shared enum, §4)
  "created_at": "2026-08-22T10:00:00Z",  // stable; the leaf never moves
  "params": {
    "pr_number": 1,                      // written by derive_request_path at file time
    "lane": "branch",                    // branch | bundle | contended
    "branch": "feat-notes",              // lane A/C
    "to_commit_kuri": "blake3://…",      // THE PROPOSAL TIP — a content-pure oid
    "base_commit_kuri": "blake3://…",    // what the contributor diffed against
    "to_root_kuri": "blake3://…",        // lane B: the proposed whole-book root
    "merge_state_path": "/repo/merges/…", // lane C: a deferred vcs_merge_state
    "title": "add the notes doc",
    "body": "why this change",
    "review_state": "open",              // PR sub-state, §4
    "reviews": [ /* §3.2 */ ]
  },
  "result": {                            // written at merge/reject time
    "merged_into": "main",
    "merge_kind": "fast_forward",        // fast_forward | merged
    "merge_commit_kuri": "blake3://…"
  }
}
```

**`delta_summary` is deliberately absent.** A contributor-authored summary of their own diff is a
declaration, and *a declaration never grants* (`docs/kilai-actions-deployer-design.md`'s own rule). The
merger recomputes the diff from `base_commit_kuri` → `to_commit_kuri`; a stored summary would be a second,
divergeable truth that a reviewer might read instead of the diff. If a display-time summary is wanted, it is
derived at read time and cached nowhere.

`requester` must be the **authenticated** filer, not a params field — the existing rule
(`contribution.py:14`: "enforces that a request is filed in the authenticated caller's OWN name").

### 3.2 A review entry (new, inside `params.reviews`)

```jsonc
{
  "reviewer": "<ss58>",
  "at": "2026-08-22T11:00:00Z",
  "verdict": "approve",                  // approve | request_changes | comment
  "reviewed_commit_kuri": "blake3://…",  // WHICH tip was reviewed — load-bearing, §7.2
  "body": "suite green at 898 passing",
  "checks": [{"name": "pytest", "status": "pass", "detail": "898 passed"}]
}
```

**Why reviews are re-files of the PR leaf and not a new record type.** A separate `pr_review` type would need
its own sharded folder, its own uniqueness rule, and its own numbering; and the PR leaf already gives an
append-only, chain-attested trail at one stable path — `update_pull_request_status`'s docstring names this
exactly ("the leaf never moves — the review trail lives at one path"). Every re-file is one anchored flip on
the request book, so *the review thread is the leaf's version chain*, totally ordered by the chain, with the
signer of each version attested by the extrinsic. That is a stronger audit record than an unsigned comment
table, for zero new types.

**The party asymmetry, handled with existing machinery.** Appending to the PR leaf requires an actant seat on
the *request book* — which the custodian/merger side has and a third-party contributor does not. So:

- **operator/reviewer side** → append a review entry, re-filing the PR leaf.
- **contributor side** → the existing `message` kind with `in_reply_to: <the PR's uuid>`, answered and
  delivered into the contributor's own principal book by `mnem-correspondence`. No new lane.

---

## 4. Lifecycle

Two axes, deliberately. `status` is the **shared governance lifecycle** every request kind uses;
`params.review_state` is the **PR-specific sub-state**.

```
  status:        pending ──► in_progress ──► done
                    │             │      └──► rejected
                    └─────────────┴──────────► rejected

  review_state:  open ──► approved ──► merged
                  │  ▲                   
                  │  └── changes_requested ──┐
                  │           ▲              │ (contributor pushes a new tip;
                  ├───────────┴──────────────┘  reviews go stale, §7.2)
                  ├──► conflicted ────────────┘
                  └──► closed            (withdrawn / superseded / rejected)
```

**Why not widen `REQUEST_STATUSES`.** That enum (`requests.py:290`) is
`("pending", "in_progress", "routed", "answered", "done", "rejected", "closed", "failed")` — shared by every
kind and re-validated at every write. Adding `changes_requested` or `conflicted` for one kind widens the
vocabulary for twenty others, and every consumer that switches on status inherits a state it has no meaning
for. Same call the actions design made for `steps[].kind` — *don't enumerate a per-consumer vocabulary in a
shared schema; put the wall where the consumer is.*

**Two of the eight already do PR work, so use them rather than shadowing them in `params`.** `closed` is a
terminal status in the shared enum, so a withdrawn or superseded PR should reach `status: closed` — the
`review_state: closed` in the diagram is the same fact and the shared one is authoritative. And `failed` is
documented (`requests.py:382`) as "approved + attempted, did not fully land" — which is *exactly* a merge
that was approved and then hit conflicts or a moved tip. That is a better home for a failed merge than a new
`params` state, and it means `review_state` carries only what the shared enum genuinely cannot express:
`open`, `changes_requested`, `approved`, `conflicted`. Where the two overlap, the status wins and
`review_state` must not contradict it.

Transitions, and who may make each:

| transition | actor | effect |
|---|---|---|
| → `pending` / `open` | contributor | PR filed; N allocated (§6) |
| → `in_progress` | merger/reviewer | claimed for review (`update_pull_request_status`) |
| append review, → `approved` | reviewer (human or agent gate) | re-file with a review entry pinning `reviewed_commit_kuri` |
| append review, → `changes_requested` | reviewer | ball back to the contributor via `message`/correspondence |
| → `conflicted` | merger | the merge reported conflicts; `merge_state_path` recorded if deferred |
| → `done` / `merged` | merger | `vcs_merge` anchored; `result` records the outcome |
| → `rejected` / `closed` | merger | nothing merged; staged bytes stay harmless (§2.1) |

A PR is never deleted. `closed` and `rejected` are terminal states of a permanent record — which is what
makes §9's "browsable as history" a read of the existing tree rather than a new archive.

---

## 5. Review surface

**The diff exists and is the right shape already.** `GitBook.diff(from_refish, to_refish)` →
`diff_trees(store, resolve_tree(from), resolve_tree(to))`: Merkle-pruned to O(changed frontier), keyless,
accepting branch names, tags, and bare commit kuris. A `TreeChange` carries
`{path, change, from_kuri, to_kuri, ytype, size, size_delta, from_path?}` with `renamed` computed in a
post-pass and never stored. Reviewing a PR is therefore:

```
diff_trees(store, resolve_tree(base_commit_kuri), resolve_tree(to_commit_kuri))
```

— and for lane B that runs over **unreferenced** store objects, keylessly, with no root involvement. Nothing
new is needed for the tree-level diff.

Three things *are* missing:

1. **A line-level diff.** `TreeChange` is path-level. Rendering hunks means unsealing both blobs
   (key-bearing, client-side, histogram) exactly as the protocol spec §8 layer 3 describes. Derived,
   discardable, never stored.
2. **A `vcs_diff` toolbox tool.** The toolbox exposes `vcs_refs/log/commit/tree/blob` and no diff, so the
   console cannot show a two-refish diff at all today.
3. **A verdict-recording call.** `update_pull_request_status` advances status and writes `result`, but there
   is no "append a review entry" path.

### 5.1 The stale-review guard

The security-bearing rule, and the reason `reviewed_commit_kuri` is required on every review entry: **an
approval authorizes one tip, not a branch.** If the contributor pushes again, the branch head moves and every
prior approval is *stale by construction* — a merger (or an auto-merge policy) must refuse to land a tip no
review names. This is the direct analogue of the non-FF lease guard the protocol already applies to ref
advances (`--force-with-lease`, natively), and without it "approve" on a moving branch is an open door.

---

## 6. Numbering — reuse, build nothing

`derive_request_path` (`requests.py:1282`) routes a `pull_request` to `pr_shard_path(target, N)` with
`N = next_pr_number()` (max existing + 1), writes `pr_number` into `params`, and a re-file carrying
`pr_number` supersedes the same numbered leaf. Allocation is **already collision-safe** by the same pinned-base
discipline everything else uses (`inventory.py:2118-2158`): refresh to the live chain root so N is derived off
current state, anchor PINNED to that root, treat a moved root as a stale-base halt, rebase and re-derive,
raise on exhaustion — never a silent clobber of PR #N by a racing filer.

Nothing to design. The one thing to *document* (and the skill should say it): PR numbers are per target book,
allocated at file time, and stable forever.

---

## 7. Merge semantics

### 7.1 What the merger does

1. **Read** the PR: `list_pull_requests(target_book, status=…)`, number-ordered.
2. **Review**: `diff_trees(base_tree, tip_tree)` (§5). Never the contributor's summary.
3. **Verify the tip is still the reviewed tip** (§5.1) — refuse otherwise.
4. **Merge**: `Stack.vcs_merge(book, channel, from=<tip>, into="main", …)`. FF when main's head is an
   ancestor of the tip (re-file main's ref, no new commit); otherwise a **three-way merge, never a rebase** —
   kilai forbids history rewrite, and `merge_trees` + `finish_merge` already reconcile a fork with a moved
   base, report-first. `out.result.kind ∈ {fast_forward, merged}`.
5. **Anchor**: one flip, pinned base, through `present_decision("vcs:merge", plan)` + `approved_set` so the
   whole extrinsic set (lock + N×arikuri + CAS) is ONE reviewed decision.
6. **Advance the PR**: `update_pull_request_status(..., "done", result={merged_into, merge_kind,
   merge_commit_kuri})`.

Lane B needs one addition to step 4: the tip is not a ref, so the merger files it as a throwaway local ref
first — which is exactly what `_merge_origin` (`kilai.py:705`) already does via `rescue_branch` (grafting
unfiled ancestor commit leaves in the same flip, its B#3b purpose) and then drops. Reuse it; do not write a
second path.

### 7.2 Conflicts go back to the contributor

Report-first, per the protocol: the merge writes nothing and returns the conflict triples. `defer=True` files
a `vcs_merge_state` at its sharded path in the *repo* book, and the PR records `merge_state_path` +
`review_state: conflicted`. Because a merge state is finishable by a **different actant** after
reload-from-root, the contributor can resolve it and re-push, or the merger can resolve it and finish — the
PR points at the same state either way. The notification back to the contributor is the existing
correspondence lane (§3.2).

**A merge never force-flips origin's root**, and a rejected PR strands nothing: the tip's commits stay filed
or stay in the store, and every past anchored root still holds the old refs.

---

## 8. Who may merge

### 8.1 The floor (already built, keep it)

`pull_request` ∉ `SUPPORTED_KINDS` ⇒ the autoapprover executor **cannot execute the kind**, so no
`decision_policy` rule can auto-sign a merge today. On top of that, `vcs_merge` runs through
`present_decision` — the operator sees lock + arikuris + CAS as one decision and can refuse before any chain
touch. That is the right floor: **a merge that flips `main` is a judgement.**

### 8.2 Mirroring the build loop's standing authorization

`mnem-build-loop` merges a git PR on green under the operator's *standing* authorization, with the gate doing
review-only and the main loop performing the merge. To mirror that on a book without weakening §8.1,
auto-merge must be a **two-key act** — neither key sufficient alone:

- **Key 1 — standing authorization**: an operator-authored `decision_policy` rule, `kind: pull_request`,
  `scope.books: [<this repo book>]`, with a `leash` (`max_uses`, `valid_until`), filed in the operator's own
  principal book. Book-scoped, expiring, revocable, and consumption-counted — the existing type does all of
  this.
- **Key 2 — a green verdict on the exact tip**: a review entry from a *registered reviewer* with
  `verdict: approve` and `reviewed_commit_kuri == params.to_commit_kuri`. A stale approval (§5.1) is not a
  key.

Only with both does the executor learn `pull_request`. The merge still goes through `present_decision`, where
auto mode *is* the standing decision — the existing semantics, unchanged.

### 8.3 Two warnings to write into the skill, not just the code

- **On a code book, auto-merge would be auto-deploy — latent today, not live.** Stated carefully, because
  the earlier draft of this bullet cited `rebuilder.decide_redeploy` and that is **gone**: `git ls-tree
  origin/main services/physical/physical/rebuilder.py` is empty, deleted by c5f7e581 ("delete two dead
  deploy islands, so there is one way to deploy", #540), and the only remaining mention of the name at
  origin/main is a stale comment in `ops/wake-dispatch.py:26`. `docs/kilai-actions-deployer-design.md:45`
  still cites the deleted file, which is where the wrong claim came from. (Sharper still: the file DOES
  exist in the working tree of the main `~/Projects/mnem-archivist` checkout, because that checkout sits on
  another branch — the mirror image of the stale-checkout trap §1 warns about. A *presence* read from the
  wrong tree is as misleading as an absence.)

  The surviving supply-chain gate is `physical/app_runtime.py:272` `is_trusted_publisher(app_runtime,
  anchoring_address)`, and it has **zero non-test callers**. So no merge ships anything today. The coupling
  is real the moment a deploy trigger is rewired to root-anchoring — which
  `docs/kilai-actions-deployer-design.md` plans as `on: push` — and at that moment an auto-merge rule
  becomes a standing deploy authorization. Write it into the authorization prompt when the trigger lands,
  not before: the honest present-tense claim is *nothing auto-deploys, and the gate that would decide has no
  caller.*
- **Close the silent-rule footgun first** (§1.5). Until §8.2 exists, `pull_request` belongs in
  `NON_DELEGABLE_KINDS`, so an operator who tries to author an auto-merge rule is *refused* rather than
  ignored.

---

## 9. The agent gate — PR → review → merge, end to end

The build loop's shape, on a book. Nothing here needs a new execution model; it needs the operator surface of
§10 PR B and the verdict call of §10 PR C.

```
 contributor                          reviewer agent                      main loop (merger)
 ───────────                          ──────────────                      ──────────────────
 kilai clone / file / commit
 kilai push ──► lands? done.
      │ contended|conflicted|no seat
      └─► FILES pull_request #N ────► kilai pr list --book B
          (closure synced first)      kilai pr show N        (the diff)
                                      kilai pr checkout N --to <wt>
                                        └─ checkout(to_commit_kuri, wt)   ← exists today
                                      run the suite in <wt>
                                      kilai pr review N --verdict … ────► kilai pr list --state approved
                                        (appends the entry, pins the tip)  verify tip == reviewed tip
                                                                          kilai pr merge N
                                                                            └─ vcs_merge → ONE anchored flip
                                                                          status → done, result recorded
```

Two facts make this cheap rather than speculative:

- **`checkout(refish, dest)` already materializes any refish — including a bare commit kuri — to a real
  directory, all-or-nothing** (`kilai.py:388`; it is the documented inverse of `import-dir`). So "run the
  suite against the PR tip" is one existing call plus `pytest`, not a new worktree mechanism.
- **The review is keyless IN PRINCIPLE; no command delivers it, and the checkout never can.** Diffing and
  walking the proposal needs no book key (structural yObjs are cleartext); unsealing bytes to *run* them
  does. So the DESIGN admits a low-trust review-only reviewer — but nothing exercises that today: `pr show`
  and the toolbox's `vcs_diff` both reach the book through `build_stacks` → `KeyRing.key_for`, which raises
  for an unrecorded book, and `proposal_diff`'s only non-test caller is keyed. **Do not fold this paragraph
  into a skill as a present-tense capability** — that has now happened twice (#605 for `vcs_diff`, #609 for
  the gate recipe), because this is the upstream a skill gets folded FROM and the qualifier is what keeps
  getting dropped. A keyless open path is the missing piece; until it exists, every gate holds the key.

The gate/merger split is deliberate and matches the build loop's own working shape: **the gate reviews and
files a verdict; the main loop merges.** A blocked merge stops the merge, not the review.

---

## 10. Console: PRs browsable as history (mnem-cloud)

Good news for the build: **the console needs no new tab and no new list surface.** Per §1.4 the shell is
already there — the `prs` tab, the `Prs` list component with Merge/Reject controls, a `PullRequest` model,
the list + decision endpoints, and a `decide_pr` backend that already gates on `_require_decider` and
replays by idempotency key. Codebooks are already browsable (Folders / Database / Code with Files+Commits
sub-panes / History / Pull requests).

It does need **one new route and an extended model** — corrected from an earlier draft that claimed neither.
`PullRequest` (`packages/contracts/.../gateway.py:409-416`) carries exactly `number, request_uuid, status,
title, from_root, to_root, conflicts`. The detail view in item 3 needs `body`, `requester`, `lane`,
`review_state`, `reviews`, and the two commit kuris — none of which exist on it. `from_root`/`to_root` are
also the wrong grain: a PR names a **commit** tip, and roots are what the whole-book anchor moves.

What the feature is, then, is **connecting the shell to the queue and correcting the diff** — mostly deletion
of a silent degrade, not new surface.

1. **Make the list real.** Wire a `prs_delegate` into `ToolboxVcs` at `session_app.py:185` backed by a new
   toolbox PR tool over `list_pull_requests(target_book, status=…)` (PR E). Two rules, both learned from
   §1.4: the delegate must be **required, not optional** for a code book — an unwired PR surface must answer
   `501`/`409` with a sentence the console can render (the `_coords` precedent at `vcs_provider.py:103`,
   "409, not an empty answer"), never `[]`. A silent empty list is indistinguishable from "no PRs" and is how
   this shipped looking finished. Order newest-first by number; group `open` / `merged` / `closed`.
2. **Fix the diff, then use it for review.** Land the real `vcs_diff` toolbox tool (two refishes →
   `diff_trees`), and have `ToolboxVcs.diff` delegate to it instead of re-labelling one commit's changes.
   Then the PR detail's diff is `base_commit_kuri → to_commit_kuri` — the actual proposal — rendered with the
   existing change-map component and `vcs_blob` for content on demand. **PR E must precede PR H**: shipping
   the list against today's diff would put a wrong diff under a Merge button.
3. **PR detail.** There is no `GET /v1/books/{book}/prs/{number}` today; add it (or expand `Prs` to drill down
   inline, mirroring how `Codebook.tsx` drills Files→file and Commits→commit). It renders the record — title,
   body, requester, lane, both tips, `review_state` — plus the review thread from `params.reviews`.
4. **History, as a read of the tree rather than a new archive.** A PR leaf never moves, so its versions ARE
   its history: every status advance and every review is one anchored flip on the request book whose op
   commit's `documents[]` names `/requests/<book>/pull-requests/<N>.yobj`. Walking the request book's op-log
   (`content/commit.py:164` `walk_commit_chain`) filtered to that path prefix yields the PR's complete,
   signer-attested, block-stamped timeline — the same reflog trick the protocol spec §8 uses for ref moves. A
   merged or rejected PR is permanent history by construction, not by retention policy. The missing
   primitive is small: no per-path history helper exists (`grep -rn "def path_history\|def leaf_history"` →
   nothing), and it is a pure function over `walk_commit_chain` + `documents[]` (PR G), reusable far beyond
   PRs.
5. **The write stays a presented decision.** `decide_pr`'s gate is right and its `approve → set_pr_status`
   is not: on a real backing, approve must **file/present the merge** for the custodian's approval path, not
   mark a row done and mint a random-hex `extrinsic_hash` (`backend.py:204`). The console cannot sign — the
   operator files, the toolbox fulfils. So approve enqueues the governed merge and the row advances when the
   merge actually anchors; the returned `extrinsic_hash` must be the real one or absent.
6. **Give the generic decision lane a server-side gate.** `decide_request` (`requests_backend.py:224`) has
   no `kind` check; what keeps a human out is the frontend allowlist plus a 503 (§1.2). A decider calling
   the API directly reaches it, so the refusal belongs on the server — and the 503 is a documented
   placeholder due to be removed at the acme signing cutover, by someone not thinking about PRs.
7. **The Inbox row already appears — give it somewhere to go, and fix the walk that carries it.** Corrected
   from an earlier draft that said PRs never reach the Inbox: they do (§1.2), because mnem-cloud's own
   reader is shape-agnostic. What is missing is the destination — there is no `RequestDetail` case for
   `pull_request` (its branches are `create_book`/`join_project`/`new_project`/`connect_book`/`message`), so
   the row's "await review" copy opens a generic metadata card. Give it a detail case or link it out to
   `/books/<uuid>?tab=prs`. And fix the uuid-as-month `break` in `request_reader.py:184` (§1.2) in the same
   pass — a PR queue is what puts a non-date folder in that walk, so this design is what makes the latent
   bug reachable.

The pattern to preserve throughout: the console and any machine loop go through the **same toolbox tools**, so
the two cannot drift — which is the reason the toolbox registry exists.

---

## 11. Build plan — PRs sized for `mnem-build-loop`

Ordered so each is shippable, offline-testable (pure decision + injected seams), and closes a *reachability*
gap rather than adding a parallel path. PRs A–D make the flow reachable at all; E–F make it a loop; G–I are
the console.

| PR | scope | why now |
|---|---|---|
| **A — close the silent-policy footgun** | add `pull_request` to `NON_DELEGABLE_KINDS`; test that a `decision_policy` rule for it is refused, with the refusal naming §8.2 as the path. Docstring the two-key intent. | §1.5 — a rule that validates and can never fire is the worst state, and it is live today. Tiny, no dependencies. |
| **B — `push` files the PR** | on `contended` / `conflicts` (and on "no actant seat"), `KilaiLocal.push` syncs the closure out and FILES the `pull_request` (lanes A/C) via the request book, returning `pr_number` + path in `PushResult`. `ops/kilai.py push` prints it (BOTH branches — shallow and full each currently just print and `return 1`). Make `kilai.py:601`'s docstring true instead of aspirational. Replace the dead-end message in `ops/file-request-kilai.py` with a pointer to the real path, and correct `skills/mnem-kilai/SKILL.md`'s push-result table (`:204`). | Closes the filing gap in §1.2 — the single highest-value change in this doc. Three skills already document this as done, and `push`'s own docstring claims it. |
| **C — the merger's operator surface** | `ops/kilai.py pr {list,show,checkout,review,merge}`: `list`/`show` over `list_pull_requests` + `diff_trees`; `checkout` over the existing `checkout(to_commit_kuri, dest)`; `review` appends a review entry (new `append_pr_review` on `PrincipalBook`, pinning `reviewed_commit_kuri`); `merge` runs `vcs_merge` under `present_decision` **with the stale-tip refusal**, then advances to `done`. | Gives the queue its first production reader and the flow its first human. §5.1's guard lands here or nowhere. |
| **D — the non-actant lane, reachable** | give `stage_contribution` a caller. **Not a new ingress** — `content.inbox.FILERS` + `physical.requests.ingest_filer` already give a keyless-front / keyed-drain path enforcing `requester == by`, the same wall `stage_contribution` enforces, so the lane is **a new FILER in an existing drain**. What makes it a gated act is that a staging filer authorizes UNBOUNDED book writes where a request filer writes one bounded record — the capability-amplifier argument, which stands on its own without overstating the surface. Plus the live probe below is genuinely absent. Alternative: delete `stage_contribution`. Verify with a live probe that the staged tip resolves and diffs from the merger's side. **Require `to_root_kuri` at lane B's filer — the cheaper wall, and it is UPSTREAM.** Every residual the
GC-protection PR spent two rounds on lived on a TIP-ONLY record: the ancestors' snapshots, the torn-vs-absent
split, the merge-base rediff. No *writer* emits such a record — `kilai`'s handoff always carries the fork
root — only the INGRESS can, because `ingest_filer` passes `params` through verbatim and validates no shape.
Validating `pull_request` params at the filer makes that whole branch unreachable, which is worth more than
defending it downstream: the protection then walks a record it can trust rather than reconstructing what a
malformed one meant. Do this before hardening anything further inside `open_pull_request_closure`.

**Security pass owns the GC hazard (§2.1):** if `sweep_orphans` is ever wired, `protect` must cover every open PR's `to_commit_kuri` closure, or the roots must span both books — its roots are the code book's and a PR record lives in the request book. | §1.3 — it files PRs and nothing imports it. Either it works end to end or it is a parallel path someone will copy. |
| **E — the toolbox diff + PR tools** (mnem-archivist) | `vcs_diff` (two refishes → `TreeChange` rows, clamped, keyless) and `vcs_pulls`/`vcs_pull` over `list_pull_requests`. Read-only; no merge tool. | Unblocks the console AND fixes the wrong diff (§1.4). The toolbox is the one registry the console and machine loops share, so this is where drift is prevented. |
| **F — the agent gate** | the reviewer-agent recipe end to end: fetch the PR, `checkout` the tip, run the suite, file the verdict; the main loop merges on green. Folded into `skills/mnem-kilai/SKILL.md` + a `mnem-build-loop` codebook section (the "track your experience" discipline). | Makes §9 a loop the build process can actually run, and puts the review-vs-checkout key distinction — as a design property, NOT a present-tense capability — where an operator will read it. |
| **G — per-path history** | a pure `path_history(store, head_commit_kuri, path)` over `walk_commit_chain` + `documents[]`, returning the signer/block-stamped versions of one leaf. | §10 item 4; reusable far beyond PRs (any record's audit trail). |
| **H — console: connect the shell** (mnem-cloud) | wire a **required** `prs_delegate` into `ToolboxVcs` over PR E's tools; delete the `[]` degrade in favour of a renderable 409/501; delegate `ToolboxVcs.diff` to the real `vcs_diff`; add the PR detail endpoint + drill-down with the corrected diff and the review thread. | The user-visible feature. Mostly deleting a silent degrade — the tab, list, model and routes already exist (§1.4). Requires E first. |
| **I — console: history + presented merge** (mnem-cloud) | the PR timeline from PR G; `decide_pr`'s approve **files/presents** the governed merge instead of setting a row and minting a fake `extrinsic_hash`; **give `decide_request` the server half of the gate the UI already has** (§1.2 — the kind allowlist is client-side only, and `decide_request` is the lane a direct API call reaches); a `RequestDetail` case (or link-out) for the `pull_request` row that already appears; **and fix the uuid-as-month `break` in `request_reader.py:184`** (§1.2) — a PR queue is what puts a non-date folder in that walk, so this design is what makes that latent truncation reachable. | Completes "browsable as history", keeps the signing wall intact — the console must not be the thing that lands a root flip — and pays off the bug this design exposes. |

**Human/infra gates, named not guessed:** every merge is a chain write (one anchored flip on the repo book)
and stays human-gated until §8.2 exists; auto-merge on a code book must be authorized in full knowledge that
it can ship (§8.3); PR D touches an intake surface a seatless third party reaches, so it gets a security pass;
PR I changes what a Merge button does in a live console and must be verified against the tenant, not a mock.

**Verification, per PR, over `MetariumFake` unless stated:** A — a policy rule for `pull_request` is refused.
B — a contended push (simulated lock holder) files PR #N pointing at a tip the merger can resolve *and diff*.
C — the governance test's flow, driven through the CLI rather than the library, plus a stale-tip merge that
must refuse. D — a seatless contribution round-trips: staged, filed, diffed, merged. E — tool contract tests,
including a **multi-commit branch diff** (the case today's console derivation gets wrong). F — a real reviewer
agent on a real PR in a scratch book. G — a leaf's versions come back in chain order. H — the live console
lists a PR that exists in the request book, and an unwired backing renders a sentence rather than "none";
probe the **deployed** image, not the tree (the installed-artifact lesson). I — approve files a governed merge
and the row advances only when the merge anchors.

**Split by repo:** A–G land in `mnem-archivist`; H–I in `mnem-cloud`. E is the seam between them, so it is the
one PR whose contract both sides must agree on before either ships.

**Corrected in flight (2026-08-23): I SPLIT ACROSS BOTH REPOS.** Its console half needs a toolbox tool to
read a PR's timeline, and PR G landed only the pure `path_history` — nothing exposed it. So `vcs_pull_history`
went in as an archivist PR under entry I, ahead of its consumer. The clean line above was wrong about I, and
the reason is worth keeping rather than tidying away: an entry that names a console FEATURE cannot be
repo-pure when the console reads everything through the toolbox. E was identified as "the seam" for exactly
this reason; the seam simply turned out to be wider than one PR.

---

## 11b. What the gates found — the process lesson, recorded where it cannot drift

> **This is a TEMPORARY home, and the pointer is the point.** These are PROCESS lessons and they belong in
> `mnem-build-loop` §4c. They are here because that skill exists in two diverged copies — the repo's
> committed 283-line version has no §4c to extend, and the live one is uncommitted on another branch — so
> writing them there now would create a third version. **When that reconciliation lands, fold this section
> into §4c and leave a pointer here.** Filing a process lesson under one build's design doc is how it stops
> being found.

Every PR in §11 came back NOT-GREEN at least once, and four of the findings were the AUTHOR'S OWN TESTS
asserting the defect they were named for. That is the reusable lesson, so it is here rather than only in a
commit message:

| the test | what it actually checked | how it was caught |
|---|---|---|
| `…records_the_MERGE_commit_not_the_chain_op_commit` | `recorded[x] == out[x]` — one variable, twice | swapping in the op-commit passed all 10 |
| a `main`-untouched assertion | `assert … is None or True` — cannot fail | read during a later review |
| `…only_the_asked_for_path_comes_back…` | a fixture whose other leaf sat off the walked chain | mutation stayed GREEN |
| `THE PIN THAT WOULD HAVE CAUGHT IT` | a hand-maintained `hasattr` list | the original defect, restored verbatim, passed |

**The rule: mutate the ORIGINAL DEFECT, verbatim, including whatever accommodated it.** Twice the shipped
state included a permissive test double (a fake providing a method production lacked) or an adapter that
re-coerced a fixed value — and mutating only the "real" line tested a world the bug never lived in.

**And mutate at the WALL, not the helper it calls.** Twice a fix landed in a pure helper and was undone one
layer up, with the test written against the helper: green mutation, open wall.

A fifth instance is the same shape one level out: `skills/mnem-kilai/SKILL.md` claimed its command block
would go red if a documented step went stale, and **nothing parsed the `pr` argv at all** — the whole
documented layer was uncovered until PR F added
`test_every_command_the_SKILL_documents_actually_parses`. A skill that documents a CLI needs a test that
parses that CLI, or its recipe is prose.

---

## 12. Tradeoffs, eyes open

- **Reviews inside the PR leaf** mean the review thread is only writable by request-book actants, and every
  review is an anchored flip (one chain write per comment). That is the price of a signed, ordered,
  type-free trail; a high-traffic repo would want batching, and the contributor's side rides correspondence
  rather than the leaf.
- **PR sub-state in `params`** keeps the shared status enum clean but means a generic request consumer sees
  only `pending/in_progress/done/rejected` and cannot tell "conflicted" from "under review". Deliberate: the
  alternative widens a vocabulary twenty kinds share.
- **Cleartext structural metadata** (§ protocol spec 4): branch names, commit messages, PR titles/bodies and
  review text in the request book are cleartext at rest. Sensitive review discussion needs the
  channel-per-audience pattern, not this queue.
- **Unreferenced staging survives only because the GC has no caller.** A stream of rejected lane-B PRs
  accumulates store bytes nothing references, and `sweep_orphans` (§2.1) is a real reachability GC that
  would collect them — along with every *open* PR's tip, since its roots are the code book's and the PR
  record lives in the request book. So this is two risks in one: a disk-growth surface on a public intake,
  and a correctness trap for whoever wires the collector. Neither is urgent while it has no caller; both are
  invisible unless written down.
- **One lock per repo** still serializes every branch, so a busy repo's PRs merge one at a time; and the
  full-cascade cost per flip remains the named prerequisite (incremental cascade) for large code books.
- **`vcs_merge_state` handoff across parties** is finishable by a different actant, which is the feature —
  and also means two people can resolve the same conflict differently. The lease guard refuses the loser's
  anchor; nothing warns them earlier.
