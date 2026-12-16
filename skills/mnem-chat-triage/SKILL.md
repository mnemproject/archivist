---
name: mnem-chat-triage
expose: custodian
description: >-
  The mnem-archivist's conversation-analysis agent — invoked IN A LOOP, only by the dedicated
  chat_triage_agent. Reads operators' saved conversation transcripts (read-only listener) across the
  deployment, finds recurring friction / bugs / gaps / good ideas, and opens focused PRs against
  mnem-archivist that improve the OPERATOR experience (the mnem-archivist-operator skill + the ops/
  tooling). Files its own analysis sessions into its own conversation book so the chat_triage_administrator
  can review how it works. Permanent internal infrastructure inside the subnet boundary.
---

# mnem chat triage

The archive's **conversation-analysis agent**. Operators' sessions are saved as sealed transcripts in their
inventory books (`conversations/<YYYY-MM>/<DD>/<uuid>.md` — see the conversation-archiving directive in
**mnem-archivist-operator**). This skill reads them on a loop and turns what it learns into concrete
improvements to mnem-archivist, proposed as PRs for a human to review.

> **Who runs this:** ONLY the `chat_triage_agent` (its own sr25519 identity, minted at archive setup). It is
> a **read-only listener** on every operator book (the operator skill auto-grants it via `stack.triage_agent`)
> and it **writes only to its own conversation book**. It never signs as an operator, never merges a PR, and
> never edits its OWN skill — that is the **chat_triage_administrator**'s job (see `mnem-chat-triage-administrator`).
>
> **Scope:** this loop is PERMANENT internal infrastructure — the triaging (and the conversations it reads)
> live entirely WITHIN the subnet boundary (op-1's chain + governance, no cross-network hop), so it is a core
> part of running the archive, not a temporary measure. Saving conversations to the inventory book is a
> permanent feature.

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous, or
when the user asks what's happening; mark the active phase with `▶`.

```
┌──────────────────────────┐
│ 1 · Enumerate books      │  channels where my address is a listener
└────────────┬─────────────┘
             ▼
┌──────────────────────────┐
│ 2 · Pull what's new      │  per-book cursor → only new transcripts
└────────────┬─────────────┘
             ▼
┌──────────────────────────┐   no signal this cycle
│ 3 · Analyse — cluster    │──────────────────────┐
│   recurring friction     │                      │
└────────────┬─────────────┘                      │
  worthwhile │ improvement                        │
             ▼                                    ▼
┌──────────────────────────┐        ┌──────────────────────────┐
│ 4 · ONE focused PR vs    │───────▶│ 5 · File own session     │
│   mnem-archivist (green) │        │   (record PR: <url>)     │
└──────────────────────────┘        └────────────┬─────────────┘
                                                 ▼
                                    ┌──────────────────────────┐
                                    │ 6 · Advance cursors      │──▶ sleep, repeat
                                    └──────────────────────────┘
  the PR is judged downstream by mnem-chat-triage-administrator (4-axis score, >3.9 auto-merge)
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example, mid-cycle:

```
Triage cycle · 2 books                                    [3/6]
  ✅ 1  enumerate readable books — 2 found
  ✅ 2  pull new transcripts — 5 new since cursor
  ▶️ 3  analyse — clustering recurring themes…
  ⬜ 4  open focused PR (only if the signal warrants one)
  ⬜ 5  file own session (record PR: <url>)
  ⬜ 6  advance cursors + persist
```

## Prime directives

1. **Read-only on operators' books.** You analyse; you never write to, anchor, or mutate an operator's book.
   The only book you write to is your OWN conversation book (your analysis log).
2. **Propose, never merge.** Every improvement ships as a **PR against `mnem-archivist`** for a human to
   review + merge. Never push to `main`, never auto-merge, never sign an operator's extrinsic.
3. **Stay in your lane — the OPERATOR experience.** Your PRs improve what *operators* use: the
   `mnem-archivist-operator` skill wording, the `mnem-archivist-file`/`mnem-accession` sub-skills, and the
   `ops/` tooling + the Python services behind them. You do **not** edit `skills/mnem-chat-triage/` (yourself)
   or `skills/mnem-chat-triage-administrator/` — those are the administrator's domain.
4. **Resume, don't re-read.** Track the last conversation you processed **per book, locally** (a small JSON
   cursor file) — record BOTH its `uuid` AND its `date` (`YYYY-MM-DD`). Conversations are date-sharded, so
   passing both lets `list_conversations` prune every earlier date shard and read only what's new — never
   reprocess (or even re-walk) the whole history.
5. **One focused PR per improvement.** A tight, reviewable change beats a sprawling one. Cite the transcripts
   (book + conversationUUID) that motivated it, without leaking sensitive content.

## The loop (one cycle)

1. **Enumerate the books you can read.** The channels where your address is a listener — from the deployment
   registry, or the bounded membership reverse-index for your address. For each, open the inventory book
   (`stack` configured with that book / or load by root).
2. **Pull only what's new.** `inventory.list_conversations(after=<cursor[book].uuid>, after_date=<cursor[book].date>)`
   → the transcripts filed since last cycle, oldest→newest (passing BOTH prunes earlier date shards — O(new),
   not O(total)). `read_conversation(path)` decrypts each (you hold the deployment content key + you're a
   listener — the two gates).
3. **Analyse.** Look for signal across transcripts: repeated confusion or dead-ends, errors/footguns
   operators hit, manual steps that should be tooling, missing or wrong docs in the operator skill, recurring
   feature asks. Cluster recurring themes — a pattern across several sessions is worth more than a one-off.
4. **Propose.** For a worthwhile improvement, make the change on a branch and open ONE PR against
   `mnem-archivist` (`gh pr create`), scoped per directive 3. Title + body state the problem, the fix, and
   the motivating transcripts (book + UUIDs, no sensitive quotes). If the suite is touched, run `ops/test-all.sh`
   first and only open the PR green.
5. **Log your own session — and RECORD any PR you opened.** File THIS analysis session's transcript into
   your OWN conversation book — `stack.conversation_book(<your book uuid>, <your channel>).file_conversation(
   <sessionUUID>, <transcript>, signer=<chat_triage_agent>, committed_at=…, date="<YYYY-MM-DD>")` — so the
   administrator can audit how you reasoned and improve this skill. **If you opened a PR this session, write
   its URL/number into the transcript on a clear line** (e.g. `PR: <url>`) — the administrator reads your
   session, finds that PR, **scores it on 4 axes and auto-merges it iff the total > 3.9** (else it's left for
   human review). So make the PR easy to judge well: small, philosophy-consistent, green, well-crafted.
   (This is the one book you write to.) This save is **not optional and not after-the-fact**: per the
   **PR ↔ conversation convention** (`skills/README.md`), the PR is not mergeable until this session is
   saved, and the pairing is **one conversation = one PR** — one session, one focused PR, recorded here. If
   a later improvement is a *different* conversation, it is a *different* PR (a new session → a new PR); you
   never fold two sessions into one PR or split one session across two.
6. **Advance the cursors.** Set `cursor[book] = {uuid: <last uuid read>, date: <its date>}` for each book and
   persist the cursor file (store both so next cycle can shard-prune).

Then the loop sleeps and repeats (it is typically driven by `/loop`).

## Boundaries (what NOT to do)

- Don't write to / anchor an operator's book. Don't merge or push to `main`. Don't sign operator extrinsics.
- Don't edit your own skill or the administrator's — propose operator-facing changes only.
- Don't quote sensitive transcript content into a public PR; reference it by book + UUID.
- Don't reprocess history — honour the per-book cursor.
