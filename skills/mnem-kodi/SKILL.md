---
name: mnem-kodi
expose: operator
description: >-
  mnem-kodi — the kodi Timeline application (SKL-1): create and drive publish-first
  photo TIMELINES, plural, over a mnem deployment. Use this WHENEVER the user
  wants to: start/create a timeline (for any purpose — personal, travel, studio,
  a build log), post photos to a timeline, read a timeline back, change a
  timeline's folder format, drain device uploads into a timeline, or ask about
  the YFF folder-format / MP metadata-policy registries. Multi-instance by
  design: one BOOK per timeline. It drives content.timeline + ops/timeline.py
  over a deployment that mnem-archivist-operator provisioned; book creation is
  the custodian's (request it via the request book when the user isn't the
  custodian). This is an APP skill — the same artifact is its store card.
app:
  id: SKL-1
  name: kodi
  kind: skill
  status: beta
  home: kodi.mnem.com
  tagline: your timelines — publish-first photo timelines, one book per purpose
  what: >-
    Share photos to mnem and they land on a timeline you own — sealed in your
    own book, anchored on your chain. Create timelines, plural: travel, studio,
    a renovation — each its own book with its own folder format (YFF), metadata
    policy (MP), and access.
  for_who: >-
    Anyone who wants their photo record to be THEIRS — not a feed on someone
    else's server.
  difficulty:
    setup: ~2 min on an existing deployment (pick a folder format + metadata policy)
    requires: [a deployment (yours, or a custodian's)]
  cost:
    model: storage only — your book's bytes on your deployment (local/GCS)
  provocations:
    - What EXIF does MP-1 strip, exactly?
    - Show me what a post looks like inside the book.
    - Can I share one timeline publicly and keep the others private?
  filers: [timeline]
  platforms: [ios, macos]
---

<!-- skill-refs-ok: kodi — in THIS file `kodi` is the APP/product name (app_id "kodi", kodi.mnem.com).
     The SKILL is mnem-kodi. See skills/RETIRED.md. -->

# kodi — the Timeline app

> **Status: engine LIVE** (live-tested 2026-07-04 on acme-archives-testnet, book ch7 — spool →
> drain → anchor verified on the real chain). Design: `docs/timeline-app-design.md`; the app model:
> `docs/mnem-application-pattern.md`; library `content.timeline` / `content.yff` /
> `content.metadata_policy`; CLI `ops/timeline.py`; ingest = the generic ingress with
> `filer="timeline"` (`docs/generic-ingress-plan.md`).

A timeline is a **book the user owns**: posting into it IS the publish (publish-first); sharing is a
later listener-grant/broadcast act, never the default. kodi is **multi-instance**: every timeline is
its own book with its own YFF (folder format), MP (metadata policy), and ACL — "start a timeline for
the renovation" creates a NEW book; nothing is ever the one hardwired timeline.

> **Talk in BOOKS and TIMELINES, never channels.** And `posted_at` is the USER'S act — choosing the
> time is first-class (default = the photo's own capture time; ask, don't assume).

## Routing — pick the flow

| The user wants… | Flow |
|---|---|
| "start/create a timeline (for X)" | **Create** (below) — one NEW book per purpose |
| "post these photos (to my X timeline)" | **Post** |
| "show my timeline / what did I post" | **Read** |
| "change how it's stored / too many posts per folder" | **Switch format** (never retrofits) |
| device uploads waiting (iOS spool) | **Drain** |
| "what formats/policies are there?" | print the registries (`ops/timeline.py formats` / `policies`) |
| a timeline book doesn't exist yet and the user isn't the custodian | file a `create_book` request via the custodian's request book (mnem-request-loop); it may name its parent `params.namespace` (placed under it from NS2a — it must already exist; required from NS1b); a new namespace is its own kind, `create_namespace` (target = the new path; params exactly `display`, `sealed`, `admin`; non-delegable, so the custodian approves every one) |
| share/publish a timeline beyond its book | listener grants → mnem-archivist-operator; public syndication → the publisher app (APP-6, when built) |

## Create (multi-instance — the defining flow)

1. **Ask the purpose** (it names the timeline and becomes the book's label).
2. **Pick the YFF folder format from expected frequency** — print `ops/timeline.py formats`, then:
   ~10/week or fewer → YFF-1 weekly (the default); sparse → YFF-2 monthly; >10/day → YFF-3 daily.
   YFF-0 flat is refused (a timeline grows).
3. **Pick the MP metadata policy** — print `ops/timeline.py policies`; the user's stance on EXIF:
   MP-1 personal (camera+time, no GPS) · MP-2 archive-everything (bytes verbatim) · MP-3 no-location
   · MP-4 no-metadata. Applied at INGEST; stripping is real (lossless byte surgery).
4. **A NEW book** for this timeline (custodian creates it — directly if the user is the custodian,
   else via the request book), then:
   `ops/timeline.py start --book-uuid <B> --channel <N> --yff <n> --policy MP-<n> [--frequency …]`
5. Record the book in the deployment registry (books map) and refresh the status panel.

## Post · Read · Switch format · Drain

- **Graph review before every post (required, Q-A7):** run **mnem-graph-review** on the photos BEFORE
  `post`: look at each one, write the caption and `--alt` texts from what they show, and settle the
  edges (the event the photos were taken at, the place, what they depict) on its review sheet. `post` files
  at once and takes no edges, so the settled edges are added as an edit of the post's record (its `graph[]`)
  in the next commit, through the Reading Room or a kilai worktree of the book (mnem-graph-review, "Doing it
  today"). Device uploads (**Drain**) file with no person present: the next attended
  session runs the round over what was drained.
- **Post**: `ops/timeline.py post --book-uuid <B> --channel <N> --photo <file> [--photo …]
  [--posted-at ISO] [--caption …] [--policy MP-n] [--alt … …]` — N photos, one post; `posted_at`
  defaults to the first photo's capture time and with neither present the user MUST choose.
- **Read**: `ops/timeline.py read --book-uuid <B> --channel <N> [--limit n]` — `posted_at` order.
- **Switch format**: `ops/timeline.py switch-format --yff <n> --effective-from <ISO> …` — appends a
  `format_epochs` entry; old shards stay; backdated posts route by their `posted_at`.
- **Drain** (device uploads): `ops/timeline.py drain --spool <dir> --book-uuid <B> --channel <N>` —
  processes the deployment's ingest spool (the iOS path: share → outbox → `POST
  /books/{book}/ingest` with `filer=timeline` → 202+ticket → this drain files it). Remote spool:
  `ops/drain-remote-spool.sh`.

## The registries (the shared vocabulary)

| YFF | layout | fits | | MP | keeps |
|---|---|---|---|---|---|
| 0 flat | `<id>` | **anti-pattern** (bounded sets only) | | MP-1 personal | camera + capture time; strips GPS/serials/software |
| 1 weekly | `W<week>/<id>` | ≤~10/week — the default | | MP-2 archive | EVERYTHING; bytes sealed verbatim |
| 2 monthly | `<YYYY-MM>/<id>` | sparse | | MP-3 no-location | all but GPS/location |
| 3 daily | `<YYYY-MM>/<DD>/<id>` | >10/day | | MP-4 no-metadata | nothing |
| 4 hash | `<aa>/<bb>/<id>` | keyed, no time order | | | |

Enforcement is at INGEST and re-checked at filing (the x:enum lesson); MP governs what is STORED —
what ever LEAVES the book is a separate, explicit egress decision (the publisher app's gate).

## What "getting it right" looks like

- Each purpose got its OWN timeline book (never overloading one), with YFF/MP chosen BY the user
  from the printed registries — and `posted_at` was the user's choice, not an assumption.
- Book creation went through the custodian (directly or via a request) — never self-provisioned.
- After posting: the root anchored (or queued to the drainer), the registry/status panel refreshed.
- Nothing left the book without an explicit grant/egress decision.
