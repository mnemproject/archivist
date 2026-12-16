# Subnet discovery + consent — the directory (`book_summary`) and the policy gate (`decision_policy`)

Design of record for how agents inside a subnet DISCOVER books they don't have access to, and how the
request loop decides WITHOUT re-prompting the operator for every routine ask. Extends
[`deployment-lifecycle.md`](deployment-lifecycle.md) (§2 owns the request-book topology this builds on) and
the request/fulfill protocol of [`two-level-authority-and-per-book-keys.md`](two-level-authority-and-per-book-keys.md).
The governing result: **two book-local yTypes + two request kinds — no chain change, no new book type, no new
chain map.**

---

## 1. The three surfaces

A governor's request book, plus the operator's principal book, now carry three complementary areas:

| Surface | Area | Book | yType | Question it answers |
|---|---|---|---|---|
| **Ask** | `requests/` | the governor's request book | `/ytypes/request/` | what is wanted |
| **Knowledge** | `directory/` | the governor's request book | `/ytypes/book_summary/` | what exists |
| **Consent** | `policy/` | the operator's OWN principal book | `/ytypes/decision_policy/` | what is pre-decided |

The `mnem-request-loop` composes them: **read the directory to know what exists, the requests to know what's
wanted, the policy to know what's pre-decided — and prompt the human only for the genuinely new.** All three
are book-local types (`content.book_local_types` — defined in `/.ytypes/`, resolved local-first, no YIP), and
all three live alongside — not inside — the 7 infra folders (`directory` + `policy` join `requests` in
`NON_INFRA_TOP`, so the census/reconcile never see them).

## 2. The directory — the layered `book_summary` card

`physical/directory.py`. One card per content book — a self-description filed by an actant that WORKED in it
— read by agents who can't (yet) read the book itself. The card is **layered**, coarse to fine; the altitude
is simply what the writer includes:

1. **identity** — `book_uuid` (the described book; also the record's `uuid` — one entry per book) +
   `channel_id` (an integer channel id, never a URL — the logical/physical rule holds in the directory too).
2. **`one_liner`** (required) — the scan line; the "tool description" an agent reads when deciding whether to
   ask. Advisory ≤ ~160 chars.
3. **`abstract`** — a paragraph: what's in it, why it exists, what tasks it has served.
4. **`structure`** — DERIVED facets, per path: `count`, `ytypes`, `media` (mime → count), `date_range`.
   Mechanically regenerable — the part a loop can backstop-refresh when the pin drifts.
5. **`affordances`** — the book-local yTypes defined + skills installed: what you can DO with it, not just
   what's in it.
6. **provenance** — `summarized_by` (the ss58 making the claim), `as_of_root_kuri` (+ optional
   `as_of_commit`), `summarized_at` (the caller's clock — never the module's).

**Authored vs derived.** Layers 2–3 and 5 are authored judgement (why the book matters); layer 4 is derived
fact (what's in it). The split matters for maintenance: authored text goes stale gracefully; derived facets
go stale measurably — and the pin makes "measurably" literal.

**`as_of_root_kuri` — the staleness pin.** Every card pins the described book's root at summary time. A
reader gets the CURRENT root from the chain (`channel_custodian_metadata(channel_id)`) and compares:
`summary_is_stale(summary, current_root_kuri)` (pure — True iff the current root is truthy and differs). The
pin is what turns a social artifact (someone's description) into a **measurable claim** (a description of
THAT root). A stale card is a refresh candidate, not a lie.

**Verification.** The card carries `summarized_by`, and the loop VERIFIES on-chain that the claimed address
is an actant of the DESCRIBED book's channel before accepting the card. The request book's ACL admits every
subordinate as a writer; the chain check is what keeps a request-book actant from describing a book it never
touched. (Enforced by the loop, not the module — `build_book_summary` builds; the loop judges.)

**The norm: leave the campsite mapped.** Any actant that worked in a book refreshes its card on session end
(`build_book_summary` → `file_summary`). The loop may backstop drifted `structure` facets, but the primary
writer is the agent with the freshest context.

## 3. Why the REQUEST book hosts the directory

The directory could have been its own book — rejected. The request book's actant set is already exactly the
audience: **`{governor} ∪ {its subordinates} ∪ {its parent}`** ([`deployment-lifecycle.md`](deployment-lifecycle.md) §2
— the recursive bidirectional mailbox; not restated here). So:

- **One grant bootstraps a new agent.** Its first grant — actant on the governor's request book — gives it
  BOTH discovery (read `directory/`) and the ask (write `requests/`) on one surface. No second ACL, no
  second key seal, no `DirectoryBookOf` map.
- **Listing is the custodian's CHOICE, per book.** Nothing forces a book into the directory. A sensitive
  book can stay unlisted (invisible to the tier), or be carried name-only (identity + `one_liner`). The
  directory is a courtesy the custodian extends at an altitude the custodian picks — the ACL on the book
  itself is still the only thing that grants access.

## 4. The sharded layout — and why

Both new areas shard **by the record's own uuid**, two levels × width 2:
`directory/<aa>/<bb>/<book_uuid>.yobj` and `policy/<aa>/<bb>/<uuid>.yobj` (`aa`/`bb` = `uuid[:2]`/`uuid[2:4]`
— uuids are uniform hex, so the fan-out is balanced; matches the taxonomy's UUID-keyed convention, computed
inline because `directory/`/`policy/` are not taxonomy folders). Sharded **up front**, never linear — the
design rule for any growing folder-list.

- **Refresh pattern → O(1) bucket rewrites.** A card refresh (or a policy leash consumption) supersedes ONE
  leaf and rewrites only its two small bucket folders — never an O(N) flat list yObj.
- **Merkle short-circuit → incremental sync.** A polling reader diffs shard-bucket kuris against its last
  read: an unchanged bucket kuri prunes the whole subtree without decrypting it. Full enumeration
  (`list_summaries` / `list_policies`) and point lookup (`read_summary(book_uuid)`) are the primitive reads;
  incremental sync is kuri-diffing the buckets.
- **One leaf per subject, the version trail as history.** A `book_summary`'s uuid IS the `book_uuid`; a
  policy's default uuid is deterministic in `(kind, principal)`. Re-filing supersedes in place, so the leaf's
  version trail is the description's history (directory) or the consumption/scope audit log (policy) — the
  same move `requests/` uses for status advances.

Unlike `requests/` (date-sharded on `created_at` — an append-mostly inbox), these areas are keyed on subject
identity: the question is never "what changed this week" but "what is the current card/rule for X".

## 5. `grant_read` / `grant_write` — the ask the directory sets up

Two new custodian-tier request kinds (appended to the closed `REQUEST_KINDS` enum in
`physical/requests.py`). `target` = the **book_uuid of an EXISTING book** under the custodian (vs
`create_book`, where the target is a label for a book that doesn't exist yet). Fulfilment:

1. `stack.grant_on_book(<book channel>, requester, tier="reader"|"writer", ...)` — already idempotent
   (`bootstrap/stack.py`), so a re-fulfilled request is harmless.
2. The **HUMAN-run** `ops/seal-content-key.py` seals the book's content key to the requester — never
   in-process (prime directive 5 of the loop). Read access = the listener seat AND the sealed key; neither
   alone suffices. Write is additionally scribe-gated on-chain.

## 6. The policy gate — `decision_policy`

`physical/policy.py`. The operator's standing consent, so the loop stops re-asking questions the operator
has already answered — the "always allow" of a permission prompt, made durable, auditable, and bounded.

**The schema.** One rule = ONE `kind` (never "all" — `x:enum` is `REQUEST_KINDS` minus the non-delegables)
for ONE `principal` (a principal id or ss58; optional `principal_kuri` pins the principal yObj at rule
creation so key-set drift is re-checkable). Optional **`scope`**: `books` (allowed targets for
`grant_read`/`grant_write`/`create_book`) and `max_amount` (per-request plancks cap for `grant_balance`).
Optional **`leash`**: `max_uses`, `max_cumulative_amount`, `valid_until`. Required consumed-leash counters
`uses` + `cumulative_amount` (builder defaults 0) advance by re-filing the same leaf — **the version trail is
the consumption audit log**. `effect ∈ {allow, reject}`, `status ∈ {active, revoked}`.

**Match semantics** (`match_policy` — PURE, deterministic; the caller passes `today` and the resolved
`requester_ids`): status active ∧ kind equal ∧ rule.principal ∈ requester_ids ∧ scope satisfied ∧ leash not
exhausted. The caller resolves the requester's co-controlled ids via `find_principal` — a multi-key principal
is one principal, not N prompts. **Reject beats allow** when both match: a standing reject is a firewall
rule, and a firewall that can be shadowed by an allow is not one. `consume_policy` (also pure) returns the
advanced allow rule ready to re-file; reject rules never consume — rejecting costs nothing.

**The leash.** Every standing rule should carry one. A standing approval with a budget is an allowlist
entry; without one it is a blank check. Exhaustion (uses, cumulative amount, expiry) silently demotes the
rule to a miss — back to the prompt, which is the safe default.

**Non-delegable kinds** — `revoke_address`, `add_validator`, `decommission`, `decommissioned` — are NEVER
policy-matched (`build_policy` refuses to even build such a rule). Blast-radius-asymmetric acts stay
always-prompt regardless of preferences — the same reason a coding agent never auto-approves the dangerous
tool class; and `decommissioned` is a report the governor tallies, not a fulfilment — nothing to pre-approve.

**Why the principal book is home.** Consent is **operator-local law**. Rules live in the operator's OWN
principal book (`policy/<aa>/<bb>/<uuid>.yobj` via `file_policy`), never in the shared request book: the
subnet may read what is wanted and what exists, but not what any operator has pre-decided — and the rules
ride the operator's existing book key, backup, and anchor discipline for free. Revocation
(`revoke_policy`) flips `status` on the same leaf — the rule's history, including its ending, stays at one
path.

**The prompt.** On a miss the loop asks: **allow once / always allow this principal for this kind / reject /
always reject.** "Always" writes a rule (`build_policy` + `file_policy` — leashed) and proceeds. Every
policy-gated fulfilment leaves a **three-artifact audit chain**: the request (request book) + the rule
(principal book) + the extrinsic (chain).

## 7. End to end — the iPhone survey

An analysis agent is asked "survey the photos we shot on the iPhone last year."

1. **Discover.** The agent is an actant of its custodian's request book (its founding grant). It reads
   `directory/` (`list_summaries`), scans `one_liner`s, and finds the `family-photos` card: the `structure`
   facets show `media: {"image/heic": …}` with a matching `date_range`; `affordances` list the photo yTypes.
   It checks the pin — `summary_is_stale` against `channel_custodian_metadata` — fresh enough.
2. **Ask.** It has no access, so it files `build_request("grant_read", target=<family-photos book_uuid>,
   requester=<its ss58>, created_at=…)` into the same request book (`file_request`). One surface: it read the
   card and filed the ask under one grant.
3. **Consent.** The custodian's loop lists the pending request, resolves the agent's principal, and
   `match_policy` hits the operator's standing rule — `kind=grant_read`, that principal,
   `scope.books=[<family-photos>]`, `leash.max_uses=10` — allow. No prompt: the loop fulfils
   `grant_on_book(<book channel>, agent, tier="reader")` citing the rule's kuri, `consume_policy` re-files
   the rule (uses 3 → 4), and presents the operator the `ops/seal-content-key.py` command (the key seal is
   always human-run). Status → `done`.
4. **Map the campsite.** The agent reads the book, produces the survey — and on session end refreshes the
   book's card: `build_book_summary(..., as_of_root_kuri=<current root>, summarized_at=…)` → `file_summary`.
   The loop later verifies `summarized_by` is an actant of the described channel (it now is) and the
   directory stays fresher than it found it.

Three artifacts audit the whole exchange: the request's version trail, the rule's consumption trail, the
on-chain grant.

## 8. Non-goals (explicitly not building)

- **No chain change.** No new pallet storage, no new extrinsic — channels, ACLs, and custodian metadata as
  they are.
- **No `RequestBookOf`** (already rejected — [`deployment-lifecycle.md`](deployment-lifecycle.md) §2) and no
  `DirectoryBookOf` either: the directory rides the request book's existing resolvability.
- **No directory book.** `directory/` is an AREA of the request book, not a book type; `policy/` is an area
  of the principal book. No new book types, no new keys, no new seals.
- **No global yTypes / YIP.** Both types are book-local, like `request` and `agent`.

## 9. Invariants

- **Callers own clocks** — `summarized_at` / `created_at` / `today` are always passed in; no `datetime.now()`
  in any module.
- **No physical URLs in any yObj** — `channel_id` is an integer id; the logical/physical boundary holds.
- **Every filed yObj validates** through the book-local resolver, strict, schema required.
- **`directory/` + `policy/` in `NON_INFRA_TOP`** — census/reconcile ignore them.
- **Non-delegable kinds never policy-match** — two walls: `build_policy` refuses to author the rule, and
  `match_policy` refuses to return one even if a hand-built rule reaches the book (`x:enum` is a hint the
  resolver does not enforce, so filing alone is not the wall); the prompt is structural, not behavioral.
- **Reject beats allow. Reject never consumes.**
- **Key seals stay human-run** — `grant_read`/`grant_write` fulfilment inherits `create_book`'s
  `ops/seal-content-key.py` discipline verbatim.
