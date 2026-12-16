# mnem-archivist skills — the comprehensive operator suite

Everything needed to run a chain-first content archive, **bundled with this repo**: clone it, install the
skills, fork the two infra repos, and follow the operator skill to a running archive.

`ops/install-skills.sh` installs **all** of these into `~/.claude/skills/`:

| skill | for |
|---|---|
| **mnem-archivist-operator** | the master skill — INFRASTRUCTURE control plane: stand up / operate / maintain / decommission named, permanent archiving deployments |
| **mnem-archivist-file** | the day-to-day actant — file / retrieve / list / commit content in a deployment |
| **mnem-archivist** | the INTAKE judgement for "keep this for future reference" — licence resolved FIRST and enforced at PUBLICATION not intake (`personal-reference` admits any licence + marks it `non_distributable`; the redistributive tiers keep their floors, and a refusal there with a clear report is a SUCCESSFUL run), three reachable base folders + a custom box, date/uuid shard on the thing's own date, the ONE validation (sharding at ≥1 level, as a verify step) plus a commit-leaf-set audit gate, every judgement recorded with the deciding MODEL NAMED, and a book-local `archive_process_report` + `.license.md` in the item's own shard folder. It DECIDES; the write goes through **mnem-kilai** |
| **mnem-graph-review** | the GRAPH REVIEW ROUND every intake runs between stage and push — real labels and descriptions from what an item shows, edges inside the batch, people/places/things/events linked to entity records in the archive's `/entities` namespace (`rel:depicts` for what media shows, `temporal:during` for the event, `rel:references` for a cited source), reuse before minting, cross-book edges as `metarium://` URIs only, the coverage line + soft-gate confirm; unattended runs never mint people; mail deposits do not run it |
| **mnem-project** | the generative counterpart — run a book as a PROJECT toward a north star (modes, milestones, install skills, book-local yTypes); inventory/archive are project types |
| **mnem-post-office** | the encrypted mail exchange — send/receive private messages between principals over a mailbox book; E2E-sealed to the recipient, relay-hosted, with substrate + book-level API sender lanes |
| **mnem-correspondence** | plain-English operator↔custodian talk over the request book (the `message` kind) — the operator files a free-text message, the custodian answers on the same yObj and closes it, the operator polls + threads with `in_reply_to`; human-answered, public (not sealed mail — that's mnem-post-office) |
| **mnem-directory** | a deployment's shared inbox answered by an agent seat — the `directory` project holds one `actant` per person who may reach the deployment by email (YIP-0031) plus the agent's memory of them; the scheduled run looks each sender up, loads their processing environment (a project's codebook `PROCESSING.md` + databook) and memory, acts there, notes what it did. ONLY registered actants' mail is processed; strangers' stays unread for the operator |
| **mnem-concierge** | the CUSTODIAN's own concierge — "mnem concierge" in a chat gives the story so far (yesterday to today, as a story) and what waits on them, does the work they ask for, and keeps a summary of the conversation; a daily routine writes the next chapter after reading the ones before and mails it to the custodian alone. Memory: `/.memory/custodian/` in the directory databook (`content.custodian_memory`) |
| **mnem-operator** | the operator-side CONNECTOR — owns the operator vault (`$MNEM_OPERATOR_VAULT`, default `~/.mnem-vault`) and the connection to a hosted archive: walk the tree → narrow deployment → identity → bind → act. whoami (with its freshness stamp), list, join (backup-gated), refresh, correspond, and the discovery→join flow (`discover` → the custodian's curated share → `join_project`/`connect_book` with the SHARED coords). Client software connects through it and never touches vault internals |
| **mnem-update** | keeps a link-installed mnem-archivist / mnem-reading-room current: `check` watches the code channel's root on chain, and `install` (only after the operator's yes) verifies the publisher signature, SHA-256 and every file's blake3 before switching. Keeps one previous version for `rollback`; never replaces a git checkout |
| **mnem-operator-recovery** | the readiness/recovery discipline that PRECEDES any live/irreversible op after a context reset or memory loss — rebuild + VERIFY identity/addresses/tooling/gates from authoritative sources (principal-book whoami, the index, the governing skill, the custodian) instead of improvising a chain write from fragments; then re-codify what you rediscover. Routes the actual op to mnem-kilai / mnem-archivist-operator / mnem-request-loop / mnem-correspondence |
| **mnem-blog** | write a blog post from what the archive holds — quote records with kuri · transaction · block · kuriscan link + QR, figure captions with URLs, numbered references; `scripts/capture_refs.py` archives every cited page (HTML + screenshot + PDF + `source.json`); the post lives at `/uploads/<author>/<post>/` in the project's archive databook, every save a new version at the same path (browse/restore by kuri); collaborators fetch it from the Reading Room to publish, or send notes via the project inbox |
| **mnem-chain-report** | a 60-second narrated VIDEO of a chain's health (check-ins, avg block time vs target, finality lag vs the index's threshold → healthy / concerning / stalled), age, channels and books; one generic `tools/chain_report.py --config <deployment.json>`; local Kokoro voice with an IPA name lexicon agreed by ear |
| **mnem-chain-sleep** | put a chain tenant to SLEEP into a project on another, running chain (host code book = chainspec verbatim; host data book = the archive node's block ranges + the `chain_sleep` record) and WAKE it later at the same genesis and head F; contents stay the tap disks' job (docs/chain-sleep-mode.md) |
| **mnem-accession** | long-term preservation — accession a disk (+QR), copy/migrate a mnembook as a unit, fixity, migration alerts |
| **mnem-selfhost** | the Archivist's front door: set up your OWN archive with mnem cloud's sign-in and custodian console, cloud mode (your own GCP project, App Engine) or local mode (S4, not built). Walks the archive half (arann) then the console half (mnem-cloud `ops/selfhost/`), prices before it spends, leaves words, spends and sign-ins to the person |
| **mnem-domains** | domain names + resource↔URL mappings + product naming — map a resource to a host, spin up dev/testnet subdomains, PROMOTE to mainnet (freeze the URL permanently), look up a URL; custodian-rooted, book-recorded, testnet-default/mainnet-immutable/append-only. The entry point for any domain/host/mapping ask; routes rename → mnem-rebrand, DNS/deploy → mnem-arann |
| **mnem-rebrand** | rename a product/domain EVERYWHERE — decoupling-first (a display-name/host change is a one-record `product`/`domain_mapping` edit), the residual code-symbol sweep via `ops/rebrand.py` + an assert-no-stragglers gate |
| **metarium-chain-operator** | operate + govern a Metarium solochain (lifecycle, sudo, forkless runtime upgrades) |
| **metarium-chain-deployment** | build + deploy + run a Metarium/Substrate solochain on GCP |
| **mnem-chain-acl** | the mnembook on-chain ACL (actant/listener sets) |
| **yettagam-software-design** | design yObjs / yTypes (schema shape, inheritance) |
| **mnem-app-data-modeling** | design an APP's data model with the user (sub-skill of mnem-application-creator) — gather+iterate requirements, model yTypes (reuse yettagam.net standards; custom only for the new), a folder taxonomy with ≤1000 entries/path, build the store/retrieve scripts, then simplify + security-review; the app's backend is the databook(s) it designs |
| **com-mnem-data-modelling-auditor** | THE single authority for whether a write is well-modelled: (A) every declared yType RESOLVES (global bundle or book-local `/.ytypes/`), (B) every yObj VALIDATES through the one gate (`validate_yobj_strict`), (C) every growing folder is SHARDED — the leaf's IMMEDIATE PARENT is a bucket, not merely some ancestor. Owns the rule statements formerly duplicated (and contradicting) across mnem-archivist §5/§8, mnem-app-data-modeling §3, yettagam-software-design; records honestly that the commit audit is a RECORD, not a gate (1 of ~10 commit lanes, `passed` never raised) and what it would take to bind it |
| **yettagam-yip-governance** / **yettagam-yip-submission** | publish a type to the open schema (propose / merge / deploy a YIP) |

## Install

```bash
ops/install-skills.sh        # symlinks every skills/*/ into ~/.claude/skills/
```

## Source of truth — this directory, and nothing else

**`skills/` in this repo is canonical. `~/.claude/skills/<name>` is a SYMLINK into it, never a copy.**
There is exactly one SKILL.md per skill; the two paths are the same inode. A lesson written through
either path is the same edit, and is versioned here.

That matters because the suite's own discipline is that operational lessons are written *into* SKILL.md
so they durably change behaviour. A second copy would break that both ways: a lesson written to the repo
would never reach the running skill, and a lesson written to the installed copy would be unversioned and
unreviewed. `~/.claude` is not a git repo — anything that lives only there is one `rm -rf` from gone.

Three consequences worth stating, because each has bitten:

- **A real directory in `~/.claude/skills/` is a bug, not an install.** It shadows the repo, and edits
  here stop reaching the running skill — `installed-artifact ≠ source`, applied to the skills themselves.
  `ops/install-skills.sh` removes such a copy before linking.
- **Install from the MAIN checkout, never a worktree.** `ops/install-skills.sh` points every link at the
  tree it is run from. Run it inside `.claude/worktrees/<x>` and the whole suite dies when that worktree
  is removed.
- **The links resolve to a WORKING TREE, so the live suite is whatever branch the canonical checkout is
  parked on** — not `main`. Leave that checkout on a feature branch and a skill merged to main is
  reachable from no session, while uncommitted edits in it are what every session actually runs.

`ops/check-skills-installed.py` gates all of it (run by `ops/test-all.sh`): every bundled skill installed,
as a symlink, into the canonical checkout, and that checkout current with `origin/main` **by content** —
not merely holding the same set of skill NAMES, which is what it compared at first and why a merged
commit that rewrote a `SKILL.md` left it green while every session served the old text. A *foreign* entry
is reported and, if undeclared, noted rather than failed: `~/.claude/skills` is user-scoped, so another
repo's skill is not this repo's error to fix. It no-ops where nothing is installed, so CI and fresh clones
stay green.

### Skills that are NOT ours

A skill in `~/.claude/skills/` that is not in this directory is **user-scoped** and belongs to whatever
project it drives. That is legitimate — but it must be declared in `FOREIGN` in
`ops/check-skills-installed.py`, naming the repo that versions it, so the split is explicit instead of
accumulating by accident. An entry there is a promise that the skill has a source of truth somewhere; it
is not a licence to be unversioned.

## Repos it drives (fork your own)

The suite is the *brains*; the *code/infra* lives in sibling repos:

| repo | role | obtain |
|---|---|---|
| **mnem-archivist** (this repo) | Python services + the whole skill suite | `ops/setup.sh` |
| **mnem-media-server** | the Rust `:8066` content gateway | **fork + keep your own**; `cargo build` |
| **the chain** | the chain to anchor on | **fork + keep your own**; deploy via the bundled chain skills |
| **yettagam** (`yettagam-net-website`) | the open schema / yTypes | clone (public) |

Per deployment you also bring: storage (a directory or an object-store bucket + creds) and a content key +
actant signer key(s) in your own custody.

## Quickstart (new operator)

```bash
git clone <mnem-archivist> && cd mnem-archivist
git clone <your mnem-media-server fork> ../mnem-media-server && (cd ../mnem-media-server && cargo build)
git clone <your chain fork> ../chain
git clone <yettagam-net-website> ../yettagam-net-website
ops/setup.sh && ops/install-skills.sh && ops/test-all.sh
# then invoke the master skill:  "set up an archive called <name>"
```

## Self-contained

All skills in this suite — the archivist skills plus the bundled chain (`metarium-chain-*`, `mnem-chain-acl`)
and yettagam (`yettagam-*`) skills — live **in this repo** (`skills/`) and install together. The suite is a
single, comprehensive, self-contained hand-off: no other skill repo is required.

## Workflow map & progress — the suite-wide transparency convention

Every skill in this suite orients the user **visually, inline in the chat** (plain Markdown — no side
window, no files). Two renders, same style everywhere:

**1. The workflow map** — each `SKILL.md` carries a small ASCII box diagram of its own workflows/phases
and its hand-offs to sibling skills. Render it when the skill first triggers in a session, when routing
is ambiguous, or when the user asks "what's happening?". Mark the active workflow/phase with `▶`.

**2. The progress panel** — at the start of any multi-step workflow, render the full step list once,
then **re-render the whole block at each milestone** (never append line-by-line). Markers, identical
across all skills:

| marker | meaning |
|---|---|
| `✅` | step done |
| `▶️` | in progress (with a short live note) |
| `⬜` | pending |
| `❌` | failed — stop there, explain the fix below the block, re-render after recovery |

Header carries a `[n/m]` counter; step numbers stay **stable across re-renders** so "step 3 failed"
always means the same thing. One screen max; steps are the workflow's real gates, not tool calls.
Example (from the operator skill):

```
Provision "family-archive" · local                        [3/6]
  ✅ 1  chain up — block advancing, finality advancing
  ✅ 2  content store initialized
  ▶️ 3  index brain — building…
  ⬜ 4  media server on :8066
  ⬜ 5  inventory book + on-chain ACL
  ⬜ 6  registry record + status panel
```

The progress panel is *ephemeral* ("what is this session doing right now"); durable state lives in the
deployment's `OPERATOR_STATUS.md` / registry — never conflate the two.

## The PR ↔ conversation convention — one saved conversation, one PR

Coding work on this repo follows a strict pairing: **one saved conversation ⇄ one pull request.** The
transcript of the session that produced a change is saved as a conversation (the conversation-archiving
directive in the operator skill — `file_conversation` / `ops/save-conversation.py`), and that save is
**part of the PR's definition of done**, not an afterthought. The rules:

1. **Save-before-merge (the gate).** A PR MUST NOT be merged until the coding conversation that produced
   it has been **saved** to its `conversations/` book — *or* the author has **explicitly declined** to
   save it. Saving is the last gate, alongside green tests. So a merged PR always means its conversation
   was saved (or the save was explicitly waived): **when the merge happens, the conversation was saved.**
   A reviewer / merge loop treats "conversation saved?" as a checklist item and does not merge without a
   yes (or an explicit waiver). The PR body carries the signal so the merger can check it, e.g.:
   - `Conversation: saved <conversationUUID>` — saved, clear to merge on the usual gates; or
   - `Conversation: save declined by <author>` — explicitly waived, clear to merge.

2. **One conversation = one PR.** While the coder is still in the SAME conversation, it keeps committing
   to the SAME PR. A NEW conversation opens a NEW PR. The PR boundary and the conversation boundary are
   the *same* boundary — which is exactly why the operator skill nudges a fresh session at a checkpoint:
   a fresh session is a fresh PR. This tells a coder unambiguously when to reuse a PR (still the same
   conversation → keep committing) versus open a new one (new conversation → new PR).

3. **The transcript stays SEALED in the book, not committed to git.** "Part of the PR" means the save is
   a required, recorded, verifiable *step* of the PR — NOT raw transcript bytes committed into the repo.
   Conversations are sealed content in a book (per the conversation-archiving directive); committing them
   to public git would break the sealed model and leak session content. The PR **references** the saved
   `conversationUUID`; the bytes live in `conversations/`.

The `chat_triage_agent` → `chat_triage_administrator` loop already embodies this: the triage agent files
its analysis session (recording `PR: <url>` in the transcript) and the administrator can only find, score,
and merge that PR *through* the saved session — so a PR it merges is, by construction, one whose
conversation was saved. Any other coder + merger follows the same convention explicitly.

## Skill hygiene (the discipline — these skills are TRANSFERABLE TEMPLATES)

A new operator with no prior context picks up this suite to run *their own* systems. So a skill must never
bake in anything specific to a past run. The rules:

1. **No real names.** Never name a specific deployment / archive / project / chain you learned from. Use
   placeholders — `<chain>`, `<archive-name>`, `<region>` — or clearly-invented examples (`family-archive`,
   `acme-vault`, `family-chain`). A binary/file name in a template uses the generic framework name
   (`metarium-*`), never a deployment's.
2. **No live operational specifics.** No real channel ids, `root_kuri` hashes, node IPs, block numbers
   stated as fact, or deployment-specific ports. Those belong in the operator's private inventory/registry +
   memory, **not** in the shared skill. (Show shapes with placeholders: `blake3://<hash>`, `<ip>`, `channel N`.)
3. **No secrets, ever.** Keys, tokens, seeds, addresses-as-real-values — never in a skill.
4. **Worked examples are labelled as such** ("reference chain", "worked example"), not presented as *the* chain.

**Enforcement.** `ops/check-skill-names.sh` greps `skills/` for known leaked names + hash/IP patterns and
**fails** if any appear; it runs as part of **`ops/test-all.sh`**, so the green gate catches regressions.
Run it before committing any skill change. A genuine generic use that trips a pattern can be kept by
appending `skill-hygiene-ok` to that line; a real name that slipped in gets added to the script's backstop
list *while you scrub it*, not kept.

## Renaming a skill — the routing gate (`skills/RETIRED.md` + `ops/check-skill-refs.py`)

A skill name is an **internal identifier**: the Skill tool resolves it and sibling skills route by it. A
stale name does **not** error — it silently fails to route, so a rename can leave ~20 dead routing rows
behind with every suite still green (that is exactly what the 2026-07 `kilai/kodi/arann → mnem-*` rename
did on its first pass). So:

1. Add the old name to **`skills/RETIRED.md`** with its replacement, plus a line recording what the token is
   **still live as** (a module, a CLI, an `app_id`, a host, a launchd label) — those uses must NOT change.
2. Fix every **routing surface**: the `description:` frontmatter (the text the model reads when choosing
   where to route — make it LEAD with the exact new identifier), the routing tables, the workflow maps, the
   `## Boundaries` / hand-off bullets, this file's suite table, and `skill=` pointers in code
   (`content/appstore.py`).
3. **`ops/check-skill-refs.py`** (in `ops/test-all.sh`) fails if any retired name still appears as a skill
   identifier on a routing surface — a `description:` block, or a table cell that is exactly that
   identifier. Prose about the mechanism or the app ("a kilai push", "arann bundles the services") is
   excluded by construction, so the gate needs no marker war. Keep a deliberate reference with a trailing
   `skill-refs-ok`, or a whole file's use of a token with `<!-- skill-refs-ok: <name> — why -->`.

**Do not expect `ops/rebrand.py`'s whole-token gate to go green for a rename like this** — it is a token
grep and these tokens stay live in other namespaces (~1,180 lines it cannot classify). Full reasoning:
`skills/mnem-rebrand/SKILL.md` → "When the token stays live in another namespace".

## Skills are the product — durable knowledge lives HERE, not in memory

The skills ARE the operating manual, and they are the **portable, version-controlled home for everything we
learn**. Two disciplines follow:

1. **Fold every new capability into the FLOWS that consume it — not just prose.** After building anything,
   it isn't done until the skill's *consumption surfaces* point at it: the **routing table**, the **workflow
   map**, the **loop/cycle steps**, the **suite table**. A capability no flow routes to is dead code the next
   operator never reaches. Then run `ops/check-skill-names.sh` + `ops/test-all.sh` (hygiene + the green gate)
   before committing.
2. **Durable knowledge goes in a SKILL, not (only) in memory — you move machines, memory doesn't.** Agent
   memory lives under `~/.claude/…`; it is **per-machine and lost on a move / new box / teammate handoff**.
   The skills live in this repo (git + `ops/install-skills.sh`), so they travel. Therefore every **lesson,
   invariant, gotcha, or pattern** worth keeping belongs in the relevant skill — canonical invariants in the
   ACL / index skills, runtime gotchas in the **mnem-arann** troubleshooting + its confirm-the-flow test,
   provisioning gotchas in **mnem-archivist-operator**, governance-decision rules in **mnem-request-loop**.
   Use memory ONLY for the recall *hook* (a one-line pointer to where the knowledge lives in a skill) and for
   genuinely machine-local *state* (a deployment's current blocker) — never as the SOLE home for knowledge.
   Before ending a session that learned something durable, ask: *"is this in a skill, or only in my head/
   memory?"* — if the latter, write it into the skill.

## Status

Built + live-validated (both North-Star evals + concurrency pass end-to-end against a live Metarium
solochain; see the operator `SKILL.md` + `docs/architecture.md`). Known gap for a *cold* operator: the
from-scratch path (no chain, no keys → running archive) is documented but not yet validated end-to-end —
every live run so far reused an existing chain + keys.

The **generic publish-first ingest surface** is BUILT (2026-07-04, `docs/generic-ingress-plan.md`):
remote members/devices write over HTTP (`POST /books/{book}/ingest`, R3 actant-gated, 202+ticket), the
operator's standing drain (`ops/ingest.py drain`) files per-envelope FILERS (`default`/`timeline`/
`request`) — the timeline is one filer, NOT the write surface, and governance asks (`ops/file-request.py`)
travel the same path into the request loop. Consumed by: operator (drain + wiring + joiner step 3),
file (Remote write), request-loop (cycle step 0), project (Remote contributions).
