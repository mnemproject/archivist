---
name: mnem-project
expose: operator
description: >-
  Run a mnembook as a PROJECT — a book driven toward a north star, passing through
  modes (forming → active → complete → preserved). The generative counterpart to
  mnem-archivist-operator (which is custodial): inventory and archive are just
  project types with a preservational north star. Use this WHENEVER the user wants
  to: start a project / set its goal (north star), add or complete milestones,
  install a skill into a book (the tooling that turns its content into artifacts),
  check "where is this project / what's next", define a book-local yType, or advance
  a book's mode. ALSO use it for vague asks like "start a project to make X",
  "what's the status of my film/game/archive project", "track this toward a goal".
  It DRIVES the content-layer primitives (content.project, content.book_local_types)
  over an already-provisioned book; it does NOT provision infrastructure (books,
  chain, ACLs) — that's mnem-archivist-operator — and the chain/anchoring it
  delegates to the metarium skills. It NEVER changes the chain runtime; project
  data is sealed yObjs in the book's content tree, anchored by the existing root_kuri.
---

# mnem — project mode

> **Status (2026-06-29): data layer BUILT + offline-green** (PM1–PM6, 347 content tests). The yObjs
> (north_star/milestone/skill) build, validate, and round-trip through the book's tree; book-local types
> resolve local-first; and the current **mode persists** (tree-content `project_state`, survives reload).
> **PENDING:** PM6b (also mirror the mode into custodian metadata — an attended chain write) and PM7
> (actually *run* an installed skill → artifact → serve it — the slides plan→draft→host vertical).

**Every book has exactly one namespace; a project is optional** (decision D7, 2026-12-05). The tree on chain
is root → namespaces → books. A project is a manifest in its namespace that names its books (and may point
into other namespaces), never their container, and many books belong to no project at all: the archive's
`/entities` volume, the people directory, principal books, request books, a team's shared volume. **Project
mode** is how you run a book (or a project's books) toward a **north star** — the single goal everything
in the book accretes toward. The north star's *disposition* is descriptive, not a different machine:
**generative** (make what isn't yet — a film, a game, an artwork) and **custodial** (preserve what is — an
archive, an inventory) are reached the same way, by content accreting over time. So inventory/archive are
project types with a preservational north star; there is no separate custodial machinery.

> **Talk in BOOKS, not channels** (as everywhere in mnem): "your project book", never "channel 2".

## Before you act — preconditions

1. **A provisioned book must exist.** This skill operates over a book the **mnem-archivist-operator** master
   skill already stood up (its registry holds the book↔channel binding, the content key, and the signer's
   actant rights). If none exists → STOP and invoke `mnem-archivist-operator` to create/join one. Do not
   provision here.
2. **Writes need actant rights; reads need listener rights** on the book. A project action that files a
   yObj is a write — if the signer lacks rights, that's an ACL grant (an operator action), not this skill's.
3. **Sealed bytes.** You pass plaintext yObjs + the content key; the store holds ciphertext. Never log the key.

## Routing — pick the action

| The user wants… | Action |
|---|---|
| "start a project to <goal>" / "set the north star" | **Start a project** |
| "add a milestone" / "mark <milestone> done" | **Milestones** |
| "install <skill> into this book" | **Install a skill** |
| "where are we / what's the status / what's next" | **Project status** |
| "this project needs its own kind of object" | **Define a book-local type** |
| "advance the mode / mark complete / preserve it" | **Advance the mode** |
| "run the platform foundry" / "propose new platforms" / "approve a platform proposal" | **Foundry mode** |
| a member/device posts content in from outside (no infra) | **Remote contributions** (below) |
| create the book, grant access, provision, anchor on-chain | hand off to **mnem-archivist-operator** |
| actually *generate* the artifact (run the skill) / host it | **not built yet** (PM7) — say so |

All actions use the book's `TreeBook` (`book`), its `content_key`, and an `actant` signer — the same
trio the file actant uses. Each filed yObj seals → content-addresses → files the leaf → re-cascades the
book's `root_kuri` (so project actions are versioned commits, not blind writes).

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous,
or when the user asks what's happening; mark the active mode/action with `▶`.

```
┌─────────────────────────────────────────────┐
│ Precondition: a provisioned book            │  none → mnem-archivist-operator
└──────────────────────┬──────────────────────┘
                       ▼
┌───────────┐    ┌─────────────────────────────┐    ┌────────────┐    ┌─────────────┐
│ forming   │───▶│ active                      │───▶│ complete   │───▶│ preserved   │
│ set north │    │ · add / complete milestones │    └──────┬─────┘    │ → hand off  │
│ star      │    │ · install skill descriptor  │           │          │ to mnem-    │
└───────────┘    │ · define book-local yType   │           │          │ accession   │
                 │ · status: done-criteria vs  │           │          └─────────────┘
                 │   milestones ("what's next")│           │                ▲
                 └──────────────┬──────────────┘           │                │
                                └──────────────────────────┴────────────────┘
                                  (perpetual goal: active → preserved directly)
   every action = a sealed yObj commit → new root_kuri (existing anchoring; never auto-sign)
   remote contributions: member POSTs /books/{book}/ingest → spool → operator drain (ops/ingest.py)
   run an installed skill → artifact (PM7): NOT BUILT — say so · chain → metarium-*
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter,
re-render the whole block at each milestone, stable step numbers — see `skills/README.md`).
Example, mid-start:

```
Start project "acme-shortfilm" · forming → active              [2/5]
  ✅ 1  book resolved (operator registry), actant rights confirmed
  ▶️ 2  north star filing — /project/north_star.yobj…
  ⬜ 3  milestones seeded (script lock → picture lock → release)
  ⬜ 4  skill descriptor installed (/skills/<name>.yobj)
  ⬜ 5  mode advanced forming → active (guarded, persisted)
```

## Start a project (set the north star)

```python
from content.project import start_project
start_project(book, outcome="A finished short film, released and minted.",
              disposition="generative", kind="terminal", capture_cadence="continuous",
              definition_of_done=["a picture-locked cut exists", "released at a permalink"],
              constraints=["before the autumn show"],
              key=content_key, signer=actant)
```
Files `/project/north_star.yobj`. `outcome` is required; `disposition` ∈ {generative, custodial},
`kind` ∈ {terminal, perpetual}, `capture_cadence` ∈ {continuous, deliberate} (the builder enforces these —
an out-of-vocabulary value raises). `definition_of_done` is *verifiable, structural* criteria only — never
aesthetic judgement (the operator decides "is it good"; the system tracks "do the criteria hold").

## Milestones

```python
from content.project import add_milestone
add_milestone(book, target="script lock", predicate="an approved draft exists in /script",
              sequence=1, status="met", key=content_key, signer=actant)   # status ∈ {pending, met, superseded}
```
Files `/project/milestones/<slug>.yobj`. A milestone is a *named target state + a verifiable predicate*; it
marks progress, anchors completion, and can gate the next slice of work. Many per project — they are
instances, not new types.

## Install a skill (the book's tooling)

```python
from content.project import install_skill
install_skill(book, name="frontend-slides", entrypoint="SKILL.md", role="produce",
              skill_version="1.4.0",
              origin={"source": "https://github.com/zarazhangrui/frontend-slides", "ref": "<commit>"},
              key=content_key, signer=actant)   # role ∈ {produce, constrain, verify}
```
Files a descriptor at `/skills/<name>.yobj` (the reserved tooling namespace). Skills compose by role:
*produce* an artifact, *constrain* it (a theme/brand), *verify* it. **This records the descriptor only** —
running the skill to actually generate an artifact and serving it is PM7 (not built); say so plainly if
asked to generate output.

## Remote contributions (the ingest surface)

A project book receives content from members/devices that run no infra like ANY book — the generic
publish-first ingress (`docs/generic-ingress-plan.md`): the contributor R3-signs and
`POST /books/{book}/ingest` on the deployment's index (actant-gated on-chain), the envelope spools,
and the operator's standing drain (`ops/ingest.py drain` — a master-skill operate task) files + anchors
it. The envelope's **filer** decides *how* content becomes book content: `default` files items at their
own paths (right for most project books); `timeline` is the timeline book type's processing; `request`
files a governance ask.

**A filer is the ingest half of a book's tooling** — the same idea `install_skill` records the
descriptor for: the timeline book type is exactly "a book whose installed processing (MP policy →
`timeline_post` → YFF shard) runs at ingest, server-side, as its filer." Today filers are
DEPLOYMENT-registered (`content.inbox.FILERS` — a closed vocabulary checked at drain); a book-declared
filer (the `/skills/` descriptor naming its ingest processing, resolved at drain time) is the natural
PM7-adjacent evolution — not built, don't pretend it is. If a project needs its own ingest processing
now, that's a deployment-level filer registration (an operator act), with the descriptor recording it.

## Filing content into a project's books: the graph review round (required)

Content filed into a project's data book — by the operator through the Reading Room, by an actant with
`mnem-archivist-file`, or drained from a contributor — runs the graph review round between stage and push
(**mnem-graph-review**): real labels and descriptions, edges inside the batch, and edges to the people,
places, things and events it shows in the archive's `/entities` namespace. A drained contribution
(`ops/ingest.py drain`) files with no stage step of its own: run the round over what it filed in the next
attended session and push the edits as a new commit at the same paths.

## Project status

```python
from content.project import get_project
state = get_project(book, key=content_key)
# -> {in_project_mode, north_star, milestones (ordered by sequence), skills}
```
Read straight from the tree. Use it to answer "where are we / what's next": compare the north star's
`definition_of_done` against the milestones' `status`. **Surface, don't assert** — propose the next action
and which criteria remain; let the operator judge done-ness.

## Define a book-local yType

When a project needs an object the global schema doesn't have (`shot`, `edition`, `playtest`), mint it
**local to the book** — it inherits a global or another local type and never touches the shared schema:

```python
from content.book_local_types import define_local_type, book_local_resolver
from content.schema import validate_yobj
define_local_type(book, {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "shot", "label": "Shot", "kind": "concrete",
    "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object", "properties": {"shot_number": {"type": "integer"}},
               "required": ["shot_number"]},
}, key=content_key, signer=actant)
# validate a yObj of a local type with the book-scoped (local-first → global) loader:
load = book_local_resolver(book, key=content_key)
validate_yobj(shot_yobj, require_schema=True, load=load)
```
`inherits_from` uses the meta-schema `/ytypes/<name>/` form; resolution is local-first, so a local name
shadows a global one. If a local type proves reusable across books, graduate it to the global schema via a
**YIP** (see `yettagam-yip-submission`).

## Advance the mode

```python
from content.project import set_project_mode, MODE_ACTIVE, MODE_COMPLETE, MODE_PRESERVED
set_project_mode(book, MODE_ACTIVE, key=content_key, signer=actant)   # guarded + persisted
```
Transitions: `forming → active → complete → preserved` (and `active → preserved` for a perpetual goal that
harvests, or a direct preserve) — illegal jumps raise. The mode **persists** as a book-local `project_state`
yObj in the tree and survives a reload from `root_kuri`. Reaching `preserved` graduates the project to the
custodial lifecycle — hand off to **mnem-accession**. (Mirroring the mode into the channel's custodian
metadata — the architecturally-pure book-level home — is PM6b, an attended chain write; the tree-content
mode here needs no chain interaction.)

## Foundry mode — the platform foundry (SRV-5)

The **platform foundry** is the archetypal project book: a perpetual, generative north star — *"cover
every form of direct-to-consumer digital hypermedia as a mnem platform"* — driven by a **propose-only**
loop. It is how the PLAT-n family grows without hand-authoring every card. Full design:
`docs/platform-foundry.md`. Drives `content.foundry` over the foundry book.

**The autonomy wall (this is the whole point).** TWO stores, kept strictly apart:
- the foundry book's **own backlog** — `platform_proposal` yObjs the loop drafts
  (`/proposals/<PLAT-n>.yobj`), pending the operator's yes;
- the **official catalog** (`content.appstore`) — into which only an *approved* proposal graduates.

`propose_platform` writes ONLY the backlog. Approving is the operator's explicit act. The loop NEVER
`register_app`s a card and NEVER deploys a surface (a PLAT surface costs the custodian money) — the
same "present, don't auto-sign" discipline as the file actant and `mnem-request-loop`.

**The cycle (propose-only):**
```
survey the media landscape  →  propose_platform (draft into the backlog)  →  PRESENT the queue to the
operator  →  on YES: approve_proposal (build a kind="platform" card → register_app into the catalog →
mark the milestone met)  →  regenerate mnem.com (sitegen picks it up for free)  →  open a
thirai-shaped BUILD SLICE per approved platform (renderer + streaming + egress — its own attended PR).
```

```python
from content import foundry
foundry.seed_foundry(book, key=content_key, signer=actant)        # north star + a milestone +
                                                                  # a proposal per PLAT_ROADMAP entry
foundry.list_proposals(book, key=content_key)                     # the backlog + each status
# the operator's YES — graduates ONE proposal into the catalog (same book, or a separate registry):
foundry.approve_proposal(book, "PLAT-3", catalog_book,
                         key=content_key, signer=actant,
                         catalog_key=catalog_content_key)         # catalog_key only if a DIFFERENT book
foundry.reject_proposal(book, "PLAT-4", key=content_key, signer=actant)   # decline → milestone superseded
```
Operator CLI: `ops/foundry.py roadmap|seed|list|propose|approve|reject`. **Surface, don't assert** —
present the drafted proposals and what approving one will register + cost; let the operator decide. The
actual per-platform runtime (a `thirai`-shaped renderer + surface) is a separate, gated build, never
part of the loop.

## Boundaries (what this skill does NOT do)

- **No infrastructure** — books, ACLs, chain, deployment: `mnem-archivist-operator`.
- **No chain runtime changes, ever.** Project data is sealed yObjs in the content store; only the
  `root_kuri`/arikuris (hashes) are on-chain, via the *existing* anchoring. Signing an anchor is an explicit
  operator decision — **never auto-sign** (present the write + signer, get a yes), exactly as the file actant.
- **No skill execution / hosting yet (PM7)** — installing a skill records intent; generating + serving the
  artifact is unbuilt. Don't pretend to produce output.
- **Preservation** (fixity, copy/migrate a finished project as a unit) → `mnem-accession`.
- **Designing global yTypes / publishing them** → `yettagam-software-design` / `yettagam-yip-submission`.
