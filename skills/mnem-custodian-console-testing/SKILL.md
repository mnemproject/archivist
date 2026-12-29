---
name: mnem-custodian-console-testing
expose: custodian
description: >-
  mnem-custodian-console-testing — drive the custodian console's OWN API end to end, as the custodian,
  with no browser: approve/reject/curate a request, poll the ChainAction it enqueues to a terminal
  status, and read the fulfilment's verbatim failure. Use this WHENEVER a governed request path needs
  testing against a live tenant (deploy_service, connect_book, join_project, create_book, discover),
  whenever a console button "does nothing" and you need to see what the toolbox actually said. ONLY
  on a deployment made for tests, whose custodian asked you to test it; anywhere else a decision is theirs. It is the
  loop that surfaces the class of defect a green test suite CANNOT: missing binaries in an image,
  imports that only resolve from a repo root, env a service was never given, and an artifact handed
  between two subsystems that neither of them populates. Pair it with mnem-build-loop to turn each finding
  into a PR, and with mnem-gcp-deploy for the deploy mechanics it exercises.
---

> **Test deployments only.** This skill presses the custodian's own buttons. Use it on a deployment made for testing, when its
> custodian asked you to test it. On an archive somebody uses, a decision is theirs: open the console for them and wait
> (AGENTS.md).

# mnem-custodian-console-testing — click it yourself, then read what actually happened

> **Status (2026-08-08): distilled from a live run.** Driving one `deploy_service` request against the
> mnembyte tenant surfaced FOUR defects in sequence, each hidden behind the one before it. Every one
> passed every test suite. This file is that loop.

## Why this exists

The console is a thin client over `custodian-session`. Every button is an HTTP call you can make
yourself with a `gcloud` identity token — so "I'll ask the operator to click Approve" is almost always
a wasted round trip, and worse, it puts a human between you and the error text.

The deeper reason: **a governed request is the only thing that exercises the whole stack.** It crosses
the console, the session, a Cloud Task, the toolbox image, the archivist packages, gcloud, the chain and
the ledger. A unit test crosses none of those boundaries, and the defects live exactly at them.

## The loop

```
file (as operator) → APPROVE (this skill) → poll the ChainAction → read the failure VERBATIM
      → fix → merge → deploy → approve again
```

Re-approving is free: a request whose fulfilment failed stays `pending` and re-drivable, so the leaf
never needs re-filing. That is what makes this a tight loop rather than a setup cost per attempt.

## 1 · The three things you need

```bash
S=https://custodian-session-<hash>-<rr>.a.run.app     # mnem-cloud: ops/tenant-config.py <dep> → SESSION_SELF_URL
TOK=$(gcloud auth print-identity-token)               # Cloud Run IAM — you must hold run.invoker
ACTOR='{"user_id":"<you>","email":"<you>","org_role":"owner"}'
```

`X-Mnem-Actor` is the BFF-stamped identity the session's `require_operator` gate reads. It is a
governance act, so it is never anonymous: owner/admin only. Getting the shape wrong is a `401
{"detail":"malformed operator identity"}` — the model is `mnem_contracts.gateway.Actor`
(`user_id`, `email`, `org_role`), NOT a free-form dict.

## 2 · Read the request before you decide

```bash
curl -s -H "Authorization: Bearer $TOK" -H "X-Mnem-Actor: $ACTOR" \
  "$S/v1/requests/<uuid>" | python3 -m json.tool
```

For a `deploy_service`, also read what the console shows a custodian before the click:

```bash
curl -s -H "Authorization: Bearer $TOK" -H "X-Mnem-Actor: $ACTOR" \
  "$S/v1/requests/<uuid>/deploy-target" | python3 -m json.tool
```

`{"mode": "fresh"|"redeploy"|"unfiled", ...}`. **`unfiled` is the one to stop on**: a service that is
live with NO ledger record. Approving over it silently adopts something nobody filed.

## 3 · Approve

An approval names the request you READ. Every request row carries `ask`, a digest of what it asks for (id, kind, time
filed, requester, target, amount, params, `in_reply_to`), and the approval sends it back:

```bash
R=<uuid>
ROW=$(curl -s -H "Authorization: Bearer $TOK" -H "X-Mnem-Actor: $ACTOR" "$S/v1/requests/$R")
printf '%s' "$ROW" | python3 -m json.tool          # READ IT: this is the request `ask` stands for
ASK=$(printf '%s' "$ROW" | python3 -c 'import json,sys; print(json.load(sys.stdin)["ask"])')

curl -s -X POST "$S/v1/requests/$R/approve-shown" \
  -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" -H "X-Mnem-Actor: $ACTOR" \
  -d "{\"ask\": \"$ASK\"}"
# → {"status":"queued","action_id":"<tenant>:<kind>:<uuid>"}
```

Take `ask` from the row you read, never from a fresh read made just to approve: that would approve whatever the request
says by then, which is what `ask` exists to stop.

**A `deploy_service` that builds a codebook also needs the code you reviewed**, when the `/deploy-target` answer you
read in section 2 has `path: spec`: without `expected_root` it is always a `409`. Both values come from that answer, and
the body becomes:

```bash
-d "{\"ask\": \"$ASK\", \"expected_root\": \"<codebook_head.root_kuri>\", \"spec_kuri\": \"<spec.kuri>\"}"
```

**A `409` did nothing; read its `detail`.** "Changed after this page read it" or "nothing says which version" is about
`ask`: read the request again and decide again. The others are not cured by a new read alone: the request is already
decided, its requester is not shown to have filed it, the code or the spec moved, an earlier request with this id was
approved, no drive seat is set.

Post to `/approve-shown`, not `/approve`: a session from before `ask` ignores the field on `/approve`, and answers `404`
on `/approve-shown` with nothing done. No `ask` in the row (`KeyError`) means the same: that session is older than
mnem-cloud #633, so update it first. An `ask` of `None` is a row the session could not read; it cannot be approved.

A request changed between the click and the act is stopped by the worker ("the request was changed or taken away after
this was approved") or by the toolbox ("the request in the book no longer says what was approved"). The action then
shows `failed` with `tool_status: routed`.

A `400` here is the **approve-time gate** and is a real answer, not a failure of this method: the
request is unfulfillable as filed and the detail names what is missing. Fix the request, do not fight
the gate. A `403` means the actor is not owner/admin. A `503` means the chain path is not armed.

Reject and curate are the same shape: `POST …/reject` with `-d "{\"reason\": \"…\", \"ask\": \"$ASK\"}"` (there `ask` is optional,
and checked when sent), and for a `discover` ask, `POST …/share-shown` with
`{"shared": [the picked rows], "ask": the row's ask}`; write that body to a file and send it with `-d @body.json`, so the
rows need no shell escaping (a curated kind is answered by a SELECTION, so there is no approve for it; `ask` is required).

## 4 · Poll to terminal, then read the failure verbatim

```bash
A=<action_id>
st(){ curl -s -H "Authorization: Bearer $TOK" -H "X-Mnem-Actor: $ACTOR" \
      "$S/v1/chain-actions/$A" | python3 -c "import json,sys;print(json.load(sys.stdin).get('status','?'))"; }
until [ "$(st)" = done ] || [ "$(st)" = failed ]; do sleep 20; done

curl -s -H "Authorization: Bearer $TOK" -H "X-Mnem-Actor: $ACTOR" "$S/v1/chain-actions/$A" \
  | python3 -c "
import json,sys
d=json.load(sys.stdin)
for k in ('status','tool_status','attempts','reason','error','tx_hashes'):
    v=d.get(k)
    if v not in (None,'',{},[]): print(f'  {k}: {v}')"
```

**The `error` field is the whole point.** It carries the toolbox's own text through, verbatim — the
502/501 body and the exception. That string is the finding; do not paraphrase it before you have read
it twice.

`attempts > 1` means the task retried. `status: running` with rising attempts is work in flight, not a
hang — wait for terminal before concluding anything.

## 5 · Verify the WORLD, never the status

`done` is a claim. Check the thing itself:

| what was approved | what to actually check |
|---|---|
| `deploy_service` | `gcloud app services list` / `gcloud run services list` — AND that a `cloudrun_service` record exists (a service with no record is the audit's `unfiled`) |
| `connect_book` | mnem-archivist `ops/collect-keys.py` returns a key, and you can READ a leaf — a seat without a key is the appearance of a grant |
| `join_project` | the operator's whoami, read LIVE, shows the project + role — the vault's cached copy is stale by construction |
| `create_book` | the book resolves on the index and its key was delivered |
| `open_audit` | the run's `discovered_count` against `gcloud run services list` + `gcloud app services list` run by hand — a run that opened over a PARTIAL listing is refused (`DiscoveryIncomplete`), so a suspiciously small count means the hand's SA cannot list something rather than that the project is small |
| `close_audit` | the `audit_runs` leaf really says `closed`, with `closed_by` = the hand's own address. A refusal is the tool working: `.blockers` names what is outstanding |
| `mark_finding_external` | the mark is in the book AND the finding it disposed of is gone from `get_audit`'s `blockers` for the run that RAISED it (the findings stay frozen; the judgement over them is current). If the blocker survives, read `marks_out_of_frame` before re-marking — a mistyped `project` puts the mark out of the run's frame, where it correctly bars nothing and is reported there instead. **On the DNS surface `project` is the APEX**, never the cloud project: the tool refuses an ask that omits it rather than defaulting, because a mark under the wrong scope is anchored, immutable and disposes of nothing |
| `open_dns_completeness_audit` | the run's `unrecorded_hosts` against the Cloudflare dashboard for that zone, read by hand. An EMPTY listing and a FAILED one are the thing to tell apart: a failed listing opens no run at all (`DiscoveryIncomplete`), and a zone the token cannot see is refused rather than reported as an apex with nothing on it |
| `audit_cname_service_reachability` | **this is NOT the same audit as the one above, and the number to distrust is a clean one.** It asks whether each RECORDED cname reaches a running service; it reads no DNS and cannot see a host nobody filed a mapping for. A clean report here over an apex full of unrecorded hosts is the expected, correct output of both tools — check `dangling` (a live cname pointing at a stopped service) against `gcloud run services list`, and check unrecorded hosts through the completeness audit, never through this one |

## What this loop finds that tests cannot

All four of these passed every suite, and each only became reachable once the one before it was fixed:

1. **A binary missing from the image.** `live_runner` and `physical.appengine` shell out to `gcloud`;
   the toolbox image was `python:3.12-slim` + pip. Every chain tool passed because they talk to the
   node over RPC and never touch gcloud.
2. **An import that only resolves from a repo root.** `from ops.kilai import _build_stacks` — `ops/`
   is the CLI directory, has no `__init__.py`, resolves via PEP-420 only when the repo root is on
   `sys.path`, and is never staged into the image. pytest runs from the repo root; the image does not.
3. **Env a service was never given.** `build_stacks` read `os.environ["MNEM_OPERATOR_MNEMONIC"]` — an
   operator-shell concept. The hand has an injected signer and never set it. The seam already TOOK a
   signer and marked it unused.
4. **A build context that nothing ever fills.** `deploy_service` hands `fork_codebook`'s directory to
   the builder, and **`KilaiLocal.clone` never writes a working copy to disk — for ANY book shape**
   (`services/content/content/kilai.py`): it replicates sealed blobs into the local STORE and loads a
   `TreeBook` over them. The clone dir holds `index.db`, `kilai.json`, `origin-index.db`,
   `pending-log.json` and no source. The refusal then named a missing `app.yaml`, sending the reader
   after a FILE when the real state was an empty directory nothing was ever going to fill (#501).

   **This entry first recorded the wrong cause** — that a shallow push writes to the main tree with no
   branches while the deploy materialises a worktree FROM a branch, so the shapes disagreed. The
   branch difference is real; it is not why this failed. No shape yields files. The wrong version
   would have sent someone to fix the WRITE side and left the deploy still getting an empty
   directory. Kept visible because the correction is the lesson: a plausible mechanism that explains
   the symptom is not thereby the cause.

5. **A write its own service cannot see yet.** `POST /v1/audits` returned a complete run; `GET` and
   `/close` on the uuid it had just handed out both answered *"no audit run … in the custodian
   inventory book"*. The run was filed — a write is durable when the filer returns and visible to a
   LATER dispatch only once the root it produced is ANCHORED. Measured at ~6s on a live tenant
   (2026-08-13). Offline the fake book freshens instantly, so the window does not exist in any suite.
   **Fixed in #554**: the shared lookup re-freshens and re-reads with backing-off delays before
   reporting absence, and says what it waited for when it does.

   The generalisable form: **after any console write, the next read of that record is a different
   question from "did the write succeed"** — it asks what the chain has anchored. Never read an
   absence immediately after a write as proof of failure; and never let a tool phrase one as a
   definite "does not exist".

6. **A distribution nothing declared, imported lazily.** Every DNS route on a tenant console answered
   `ImportError: cannot import name 'secretmanager' from 'google.cloud'` — `google-cloud-secret-manager`
   was absent from the image while `mnem_contracts.secrets` imports it INSIDE the token read, so
   nothing touched it until a custodian asked about DNS. `google.cloud` is a namespace package and
   three siblings were installed, so a missing distribution reads as a missing ATTRIBUTE. Fixed in
   mnem-cloud #269, with a test that scans the shipped source for every `google.cloud.<sub>` import at
   any depth and asserts the providing distribution is in the requirements.

The pattern: **every one is a boundary the tests do not cross** — the image, the package, the process
env, a handoff between subsystems that neither side owns, and the gap between a write and its anchor.

## Reading a failure honestly

- **Take the message literally, then check it.** `no app.yaml at the code-book branch root` named a
  FILE problem when the real state was an EMPTY DIRECTORY, and "branch root" implied a directory level
  that does not exist. Diagnosing what the message says rather than what is true costs hours.
- **A generic wrapper can lie about the specific case.** A deploy failure came back with "seat state
  uncertain, needs reconciliation, do not blind-retry" — the client's stock 502 wording, about
  seating, on a request that seated nothing and had not touched the chain.
- **Distinguish refused-before-acting from failed-midway.** The containment is designed for this: the
  fleet seam has no default, so a missing seam raises BEFORE the codebook clone and before any gcloud
  call. When it holds, nothing landed and re-driving is safe. (That ordering, and the placement-id
  validation that sits beside it, land with #502 — until it merges, verify the ordering rather than
  assuming it.)
- **Never read a null as a fact.** An unreachable RPC printed `currently None`; channel `0` reads as a
  confidently EMPTY book. Both would have been reported as answers.

## Turning findings into work

Each finding goes through **mnem-build-loop**: fix → review → merge → deploy → approve again. Redeploy
the layer you changed, and verify the SERVING revision before re-testing — read the traffic entry with
`percent == 100`, never `traffic[0]`, which is a 0%-tagged revision (see mnem-gcp-deploy).

Which layer to redeploy. **Note the repo split**: the CHANGED column is mnem-archivist (where this
skill ships); every deploy script lives in **mnem-cloud** `ops/`, as does `tenant-config.py` above.

| changed | redeploy |
|---|---|
| `services/custodian-toolbox`, `services/physical`, `services/bootstrap`, `services/content` | mnem-cloud `ops/deploy-mnem-toolbox.sh` (it stages the archivist packages) |
| `custodian-session` (routes, gates, param projection) | mnem-cloud `ops/deploy-custodian-session.sh --from-datastore <dep>` |
| the SPA (`services/web/frontend`) | mnem-cloud `ops/deploy-web.sh` |

A change to the archivist that you only deployed to the toolbox will NOT reach the console, and vice
versa. Deploying one and testing the other is its own afternoon.

## Refusals to respect

- **Never approve to "see what happens" on a request whose act is irreversible.** Read
  `/deploy-target` first; a fresh App Engine deploy into a project with no application fixes that
  project's region permanently.
- **Do not blind-retry a failure that may have half-landed.** Read the containment claim in the error;
  if it does not say nothing landed, check the world before re-driving.
- **This drives a LIVE tenant.** It is the point — but the requests are real, the grants are real, and
  the bills are real.

## Budgeting a console surface against the hand — measure a REAL read

A console route that composes several tool calls is budgeting against a hand that runs `--concurrency 1`
and serializes every tool behind one lock. The calls do not overlap, so **the route's cost is their SUM**,
and it is far larger than it looks. Measured warm against a live tenant hand, 2026-09-16:

| tool | cost |
|---|---|
| `describe_principal` | 2s |
| `list_books(scope="all")` | 8s |
| `list_projects` | 9s |
| `list_project_roles` | **17s** |
| `list_operator_seats` | **18s** |

**A REFUSAL IS NOT A READ, and mis-taking one for the other cost three deploy rounds.**
`list_project_roles` was timed at 8s and budgeted as if that were its cost — but that 8s was a ROUTED
REFUSAL: the tool rejects an unregistered project uuid *without ever reading the roles folder*. A real read
of a real project is 17s, more than twice the figure the budget was built on, and the route lost that
section on every single request. **Time a tool against data it will actually answer for**, and check the
response body says what you think it does before you write a number down.

Three consequences for any surface like this:

- **The sum will not fit one console request.** The web BFF's default proxy budget is 30s. Three ledger
  facts do not fit inside it. Split the slow half onto its own route with its own budget and let the SPA
  fill it in — the fast half must never wait on the slow one, exactly as neither may block the decision.
- **Order is the design, not a detail.** When the total cannot fit, what the surface GIVES UP is the only
  real decision — so make it deliberately, by value-per-second, rather than by whatever order the code was
  written in. A first version here asked for the three ledger listings first and the 2s whoami last, so the
  call that WAS the feature was starved by the one that mattered least.
- **A slow read does not stop costing when your request returns.** `list_operator_seats` (18s), asked last,
  was still holding the hand's lock after the card had answered — starving the NEXT card's reads. A section
  that reliably fails *and* poisons the request after it is a tax, not a degradation. Drop it.

**And a sub-budget is only meaningful when something else is waiting behind it.** A route making exactly
one call must give that call its whole budget; capping it at a per-call share borrowed from a multi-call
route manufactures a timeout on a read that fits.

## An unasked question must never render as an answer

The failure this whole surface class exists to prevent, restated for the reads a console DECLINES to make.
When a route stops asking for something — for budget, for latency, for any reason — the field it would
have filled needs a state of its own:

- `not_looked_up` ≠ `not_seated` ≠ `unavailable`. An empty role list is a **reason to refuse a join**; a
  failed read is an outage; nobody-asked is neither. Collapsing the third into the first puts a fabricated
  negative under the heading a decision turns on.
- A read NOT MADE is not a read that FAILED — it does not belong in whatever the surface reports as
  degraded, or the operator goes looking for an outage that is not there.
- Say where the answer lives instead ("the Operators page lists every seat"), so the omission is a
  redirection rather than a hole.

## Related

- **mnem-build-loop** — the fix → review → merge → deploy gate each finding feeds into.
- **mnem-gcp-deploy** — the deploy mechanics, the traffic-by-percent read, and the ledger of footguns.
- **mnem-operator** — the other side: filing the requests this skill decides.
- **mnem-request-loop** — the custodian's own request handling, of which this is the testing surface.
