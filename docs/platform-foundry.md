# The platform foundry — a propose-only project that grows the PLAT family

**Status: BUILT + offline-green (2026-07-05).** The spine — `content/foundry.py`, the `widget` kind +
device faceting, self-registration (SRV-5), tests — is landed. Individual platform *runtimes* are
separate, gated build slices (thirai is the worked template; tv is its own PR). This doc is the design
and the operating cycle.

## 0 · The idea, one paragraph

mnem's catalog has a `platform` lane (`kind="platform"` → `PLAT-n`, one distribution surface each:
tv, radio, podcasts, ott, …). Today it holds one card, **PLAT-1 thirai**. The **foundry** is the
*generative engine* for that lane: an ever-running `mnem-project` book whose north star is *"cover
every form of direct-to-consumer digital hypermedia as a mnem platform — a page and a surface for
each,"* driven by a **propose-only** loop. It keeps a page-and-a-surface *planned* for every medium,
drafting proposals as it encounters new forms — and never ships anything without the operator's yes.

## 1 · Two axes, don't conflate them

The word "platform" means two orthogonal things; the code keeps them separate:

| axis | in the code | example |
|---|---|---|
| **device** — WHERE a card runs | the `platforms` attribute on every card (`appstore.DEVICE_PLATFORMS`, a closed vocab: ios/android/macos/windows/linux/web/tv) | kodi runs on `[ios, macos]` |
| **distribution** — a consumer SURFACE | `kind="platform"` — a `PLAT-n` catalog entry, one subdomain | `loops.mnem.com`, `podcasts.mnem.com` |

The home screen (mnem.com, `content/sitegen.py`) stacks three sections that fall out of this:
**Applications** and **Widgets** (each *faceted by device* — the badge names where it runs) and
**Platforms** (the PLAT-n family). `kind="widget"` and the device facet were added alongside the
foundry so the home screen the operator imagined renders directly from the registry.

## 2 · The autonomy wall — two stores, kept apart

The propose-only guarantee is structural, not a promise: **there are two stores.**

- **The foundry book's own backlog** — `platform_proposal` yObjs the loop drafts, filed flat at
  `/proposals/<PLAT-n>.yobj` (a book-local yType, mirroring `project_state`). A proposal is a
  *card-in-waiting* (tagline / what / for-who / provocations) plus a **composition sketch** (the
  media form, the distribution surface, and what existing primitives it reuses — thirai is the
  worked example). Its `status ∈ {proposed, approved, rejected}`, enforced at build AND file time
  (the [[xenum]] wall — a vocab unenforced at authoring is no wall).
- **The official catalog** — `content.appstore` cards. Only an **approved** proposal ever graduates
  here (as a `kind="platform"`, `status="planned"` card), whereupon `sitegen` renders it on
  mnem.com/platforms with zero page work.

`propose_platform` writes ONLY the backlog. `approve_proposal` is the operator's explicit act; the
loop NEVER `register_app`s and NEVER deploys — a PLAT surface costs the custodian money, so shipping
is gated exactly like `mnem-request-loop` presents an extrinsic rather than auto-signing it.

## 3 · The cycle

```
survey the media landscape
   → propose_platform            # draft a card-in-waiting into the backlog (status=proposed)
   → PRESENT the queue           # the operator sees every draft + what approving it will cost
   → on YES: approve_proposal    # build a kind="platform" card → register_app into the catalog
                                 # → mark the proposal approved → meet its milestone
   → regenerate mnem.com         # sitegen picks the new PLAT card up for free
   → open a BUILD SLICE          # a thirai-shaped renderer + surface + egress — its own attended PR
```

`reject_proposal` marks a draft `rejected` and supersedes its milestone; nothing reaches the catalog.

## 4 · What a platform actually costs to build (the honest boundary)

Approving a proposal produces a **card and a page** — free. It does NOT produce a running surface.
Each PLAT-n is *thirai-shaped*: a canvas site listing channels/sessions of one medium, streaming
from GCS via Cloudflare, egress-gated by the publisher. So a platform's real build is a separate,
operator-gated slice per medium:

- **tv** (video) — a watchable catalog over thirai broadcasts. *Owned by a separate PR.*
- **podcasts** (episodic audio) — **BUILT** (`content/podcasts.py`, thirai-shaped): an audio source
  (`add_episode` + the `podcast` inbox filer — episodes as sealed `/ytypes/audio/` leaves), a pure
  deterministic RSS 2.0 emitter (`rss_feed` — channel + item elements, `<enclosure>`s at
  already-pinned bytes, everything escaped), a redaction-gated `broadcast` egress act (through
  `content.publisher` — verifiable bundle → pinned CID → the publication ledger; never auto-publishes),
  and a `content.canvas` listing site (`sync_site`). Tests: `tests/test_podcasts.py`.
- **radio** (continuous audio) — a scheduled stream; needs streaming infra beyond scale-to-zero.
- **ott** (app-shaped video) — best as a template/re-skin over tv.

The foundry's loop makes each of these *planned and surfaced*; turning one into a running platform is
a build, gated at approval. The seed backlog lives in `foundry.PLAT_ROADMAP`.

## 5 · Code + operating

- Module: `services/content/content/foundry.py` — `PLAT_ROADMAP`, `build_platform_proposal`,
  `seed_foundry`, `propose_platform`, `list_proposals` / `get_proposal`, `approve_proposal`,
  `reject_proposal`. Composes `content.project` (north star / milestones / mode) + `content.appstore`.
- Skill flow: `mnem-project` SKILL.md → **Foundry mode** (the foundry IS the archetypal project book).
- CLI: `ops/foundry.py roadmap|seed|list|propose|approve|reject` (mirrors `ops/appstore.py`).
- Self-registered as **SRV-5 platform-foundry** in `appstore.OFFICIAL_CATALOG`.
- Tests: `services/content/tests/test_foundry.py` (+ widget/device coverage in `test_appstore.py` /
  `test_sitegen.py`).

## 6 · Not built yet (deliberate)

- **Autonomous scheduling** — the cycle is defined and hand-runnable; wiring it to a cron/`loop` so it
  proposes on an interval is a follow-up, once propose→approve is proven by hand on acme.
- **Per-platform runtimes** — the thirai-shaped build slices above.
- **A "survey the landscape" generator** — today `PLAT_ROADMAP` is a hand-seeded backlog; an agent
  that discovers *new* media forms and drafts fresh proposals is the loop's generative head, deferred.
