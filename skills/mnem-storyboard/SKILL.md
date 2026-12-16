---
name: mnem-storyboard
expose: operator
description: >-
  mnem-storyboard — the PUBLIC, shareable maker skill for mnembyte: author a
  draft storyboard reel and publish it to your mnembyte timeline, all driven by
  the AGENT from your studio/IDE. Use this WHENEVER the user wants to: make /
  author a reel or storyboard, connect their studio to mnembyte (sign up / sign
  in, create or pick a list, generate a studio API key), pick which list to post
  to, or push a finished storyboard package so it publishes public (with its
  license) on mnembyte.net. The maker authors the storyboard (delegating the
  scene/video authoring to the mnem-draft-project-creator pattern), then this
  skill connects to a mnembyte account + a chosen list via a generated API key
  and pushes the package over the mnembyte broker API — mnembyte does the kilai
  upload + the public publish SERVER-SIDE. Any coding agent that can run a shell
  + ask the user a few questions can drive it. The studio/IDE is the surface;
  there is no web UI here — the published reel lives on mnembyte.
app:
  id: SKL-mnem-storyboard
  name: mnem-storyboard
  kind: skill
  status: planned
  visibility: public
  shareable: true
  home: mnembyte.net
  tagline: make a reel, push it to mnembyte — public, with its license
  what: >-
    Author a storyboard reel in your studio, connect it to your mnembyte account
    and a list with one generated API key, and push. mnembyte assembles the
    package, uploads it (media + index + chain anchor), and publishes it public
    on mnembyte.net carrying the license YOU chose. The agent runs the whole
    flow; you make the human calls — what the reel says, which list, and the
    license.
  for_who: >-
    Makers who want to publish reels from their agent/IDE — no mnembyte web app,
    no password handling, no chain plumbing. A shareable skill anyone can install.
  difficulty:
    setup: ~2 min — sign up (or paste a saved session) + mint one studio API key
    requires: [a mnembyte account (free signup), the mnembyte studio client]
  cost:
    model: free to publish on mnembyte's hosted timeline; storage is mnembyte's
  provocations:
    - Make a 5-scene reel about my weekend and publish it CC-BY.
    - Connect me to mnembyte and show my lists.
    - Push this storyboard to my "travel" list, unlisted.
  platforms: [studio, macos, linux, windows]
---

<!-- skill-refs-ok: kilai — here `kilai` is the upload MECHANISM mnembyte runs server-side, not a
     skill reference. The SKILL is mnem-kilai. See skills/RETIRED.md. -->

# mnem-storyboard — author a reel, push it to mnembyte

This is a **public, shareable** maker skill. You (the agent) drive the whole loop from the user's
studio/IDE: **author** a draft storyboard, **connect** it to the user's mnembyte account + a chosen list
with a generated **API key**, and **push** the storyboard package. mnembyte (`mnembyte.net`) does the kilai
upload and the public publish **server-side** — this skill never touches the chain, keys, or media
buckets; it authors locally and calls the broker API.

**Faceless / no web UI.** The studio/IDE is the only surface here. The *published* reel lives on
mnembyte — a public timeline page + a subscription feed. The skill's job stops at a successful `push`.

The mechanical HTTP + credential handling is done by the **mnembyte studio client**
(`mnembyte/client.py`, module `mnembyte.client` — it lives in the app's CODE BOOK, the app's single
source of record; this repo no longer bundles a copy, so clone/checkout the code book to run it); you
own the flow and the human-judgment calls (what the reel says, which list, the license, public vs
unlisted).

## 0 · The three-step flow

```
(a) author a draft storyboard   → a package on disk (post metadata + scene artifacts)
                                  the authoring UI stays LOCAL — see 0b: post the outcome, not the tool
(b) connect to mnembyte          → sign up / sign in · create-or-select a list · mint an API key
(c) select the list + push       → mnembyte uploads + publishes it public, with its license
```

## 0b · WHAT GETS POSTED IS THE OUTCOME, NEVER THE TOOL THAT MADE IT

**The authoring surface is a DRAFT TOOL and it stays on the user's machine. The reel that is posted is the
finished animation, and nothing else.** This is the single easiest thing to get wrong in this skill,
because the authoring tool is itself an HTML page with a canvas in it — so it looks exactly like a
publishable `frame.html` and pushes without complaint.

**It has been got wrong, on the live timeline.** "The Stick" was authored as a *reel studio* — a
Movie-Maker-style editor with a **Record 20s** button, **LAYERS** checkboxes, an editable **SRT caption
textarea**, and a **timeline scrubber** — and that editor was published as the reel. It served correctly,
rendered correctly, and was the wrong artifact: every viewer got an editing tool instead of a twenty-second
short, and on the reels viewer (a 9:16 iframe) it showed a control panel with a blank stage, because the
animation only runs when a human presses Play.

**The tells that you are about to post the tool.** If the entry page contains any of these, it is a draft
surface and must not be pushed:

  · a Record / Export / Download BUTTON           · layer checkboxes or an inspector panel
  · an editable caption / SRT / script textarea  · a timeline scrubber, or Play/Pause as UI chrome
  · an entry page whose `<title>`/on-screen chrome says "studio" or "editor" (the word "draft" in a
    caption or a book path is not a tell — this skill's own private pushes are called drafts)

**Not a tell: the shell's own share recorder.** `templates/frame.html` carries a `MediaRecorder` block that
records this frame when the PARENT app posts `mnembyte:record`. It has no button and no UI — it is the
platform's share path and §a.2 says to KEEP it. The tell is a *control the viewer can press*, not the word
"record".

**What a posted `frame.html` is.** It plays on load, by itself, to completion, and then loops or ends. No
controls, no chrome, no editing affordance, nothing that waits for a click. The 9:16 canvas IS the page.
It is still `frame.html` — an HTML entry, never a bare `.webm`/`.mp4`, which is not a supported entry
point. The `templates/frame.html` shell in this skill is that shape already — start there and add the
RENDER, not the editor.

**THE FEED OWNS THE TRANSPORT, and the entry must answer it.** A timeline plays one reel at a time: the app
watches each with an `IntersectionObserver` and posts `mnembyte:resume` to the reel in view and
`mnembyte:pause` to the rest. A frame that ignores those keeps computing off-screen and is then UNLOADED by
the app's hard fallback — so it restarts on scroll instead of resuming. The shell handles both; if you
write your own entry, handle both, and expose `window.reel.pause()` / `.resume()` so the shell can drive
your loop.

**Both rules are YOURS to enforce before pushing — the platform does not refuse for you.** No server-side
shape check exists on the push path (no `reel_shape.py` anywhere; verified against the app source): an
entry that ignores the transport messages, or one carrying `<button>`/`<input>`/`<textarea>`/`<select>`,
pushes with a 200 and ships broken. So the gate is this checklist, run against the entry's TAGS (prose and
comments may still say "button"), before every push. If a server-side refusal lands in the app later, this
paragraph can name it — until then, claiming one would hand you a false backstop.

**The division of labour, stated once:** the user drives **`mnem-draft-project-creator`** (and its
video-maker) to CREATE the reel; that skill's output is a rendered animation; **this** skill posts that
outcome. The studio is how the reel was made and is no more part of it than a camera is part of a
photograph. (That creator skill is NOT bundled in this repo — it ships with mnem-cloud; install it into
`.claude/skills/` before routing to it. A session without it must not improvise a studio: author the
reel directly as `templates/frame.html` + `scripts/reel.js` — the shell already runs as-is — and push
that.)

(An earlier draft of this paragraph named a *`timeline-animator`* skill. No such skill exists — the string
occurred exactly once in the repo, on that line. A skill name that resolves to nothing does not error, it
silently fails to route, and a session sent looking for it would improvise its own authoring surface —
which is the path that produced the studio-as-reel defect in the first place.)

## a · Author a draft storyboard (delegate the authoring)

A **storyboard package** is what `POST /push` expects: the reel's **`post.yobj`** (its metadata — caption,
**license**, policy) **+ its artifact leaves** (the scene images). Author it with the
**`mnem-draft-project-creator`** pattern and its **video-maker** (the authoring front-end that composes
scenes into a reel) — that is the AUTHORING step this skill builds on. Reference it for the creative work;
this skill takes over at the package.

Land the authored output as a **directory** the client can read (`StoryboardPackage.from_dir`):

```
myreel/
  storyboard.json        # {"caption": "...", "license": "CC-BY-4.0", "policy": "MP-1", "posted_at": "..."}
  01.png  02.jpg  ...     # the scene artifacts (jpeg/png/webp/gif), in order
```

- `storyboard.json` is the `post.yobj`-shaped metadata sidecar (optional fields; caption + **license** are
  the ones that matter for a public reel).
- The images are the artifact leaves. mnembyte re-derives the on-book folder-package (`post.yobj` + image
  leaves) server-side — you supply the CONTENT, not the on-chain layout.

> **License is a human call, and it's load-bearing.** The license you set travels ON THE REEL (the post
> yObj) and governs how others may reuse it once mnembyte publishes it public. Ask the user. Self-authored
> (agent-made for the user) → theirs to license (e.g. `CC-BY-4.0`); reused source material → only a license
> the source permits. Don't publish someone else's material under a license it doesn't carry.

### a.2 · The "take" — a self-contained CREATION SUBTREE (the richer package)

A reel isn't limited to scene images. A post is a whole **folder subtree** — a `frame.html` that renders the
animation **standalone**, plus its **bundled scripts** and **artifacts**. This is **isolation, not
restriction**: your `frame.html` may run **arbitrary JS you bundle** — three.js, p5.js, WebGL, shaders —
because each reel plays inside a **sandboxed, cross-origin iframe** (scripts run, but the reel can't touch
the app's DOM/cookies/storage) under a **self+platform egress CSP** (it may fetch its OWN bundled assets and
nothing else). There is **no library allowlist** — the price is that libraries are **bundled**, never
CDN-loaded.

```
myreel/
  storyboard.json        # {"caption": "...", "license": "CC-BY-4.0", "policy": "MP-1", "posted_at": "..."}
  frame.html             # the ENTRY POINT — renders the reel standalone from the subtree's own assets
  scripts/               # your bundled JS (three.min.js, p5.min.js, your sketch.js) — NO external CDNs
  artifacts/             # images / models / audio / data leaves the frame loads
```

- **`frame.html` is the home/entry point** (must be exactly that name, at the subtree root) and it is the
  FINISHED ANIMATION — it plays on load with no controls (see §0b; posting the authoring studio instead is
  the mistake this skill has actually shipped). Start from the shell in **`templates/frame.html`** (shipped
  with this skill) and extend it — it already carries the mobile
  viewport meta, a responsive full-viewport canvas, the self+platform CSP `<meta>`, and the **share recorder**
  (below).
- **Shareable = an on-device VIDEO the reel records ITSELF.** The shell's bottom `<script>` self-records your
  canvas on a `mnembyte:record` message from the app, stamps a **mnembyte watermark + a URL/QR endcard**, and
  hands the video back out — the parent never reads your pixels (it can't; the frame is an opaque-origin
  sandbox). **Keep that script** and **render onto the `<canvas>`** so it can be captured (a DOM/`<img>` reel
  records best-effort). For **sound in the shared clip**, route your Web-Audio graph into a
  `MediaStreamAudioDestinationNode` and set `window.mnembyteAudioDestination` to it (or set
  `window.reel.audioStream` to a `MediaStream`); with no hook the shared video is silent.
- **Reference a common library from the platform, OR bundle your own into `scripts/`.** **No external CDNs,
  no telemetry** — the egress CSP blocks every third-party host, so a `unpkg`/`jsdelivr` `<script>`/`fetch`
  simply won't load. You have two allowed ways to load a library:
  - **Platform-hosted (`GET /libs`) — VERIFY REACHABILITY FROM A FRAME FIRST.** mnembyte serves a
    versioned registry of popular creative libraries at `/libs/<name>@<version>/<file>` (pin the version;
    copy the `integrity` from the `/libs` row). **But on a split-origin deployment this does NOT work from
    a reel**: `/libs` is mounted on the APP origin while frames are served from the CONTENT origin, so an
    origin-relative `/libs/…` from inside a frame resolves to the wrong host, and in a `srcdoc`/sandboxed
    frame ES-module resolution fails outright. The live deployment IS split-origin today — measured: no ES
    modules from a frame, `/libs` unreachable. So treat platform-hosting as usable ONLY after you have
    loaded one file from a pushed frame and seen it execute; classic-global builds
    (`<script src>`) over ES modules even then.
  - **Bundle your own into `scripts/` (the DEFAULT — this always works):** a classic IIFE/global build
    referenced with a **relative** path (`<script src="scripts/three.min.js">`). Use it for a version the
    platform doesn't host, a library not in the registry, **a MODIFIED build** (to modify an LGPL library
    like p5.js you must bundle your own, preserving substitution rights) — and whenever `/libs`
    reachability from a frame is unverified (see above). Bundling keeps a reel fully self-contained and
    offline-capable regardless of the registry.
- **`artifacts/` holds media/data** the frame loads by relative path. Shard a folder that would exceed ~1000
  entries (e.g. `artifacts/00/…`, `artifacts/01/…`). **Nothing enforces this for you** — the audit inspects
  path *shape*, never folder *cardinality*, and no write is ever refused for being over-full (corrected
  2026-07-28; the previous claim that "the platform enforces the YFF bound" was false). Shard it yourself, and
  check with `content.shard_audit.classify_path(p)["sharded"]`. See **com-mnem-data-modelling-auditor**.
- **The reel plays on a phone / in a native webview** — build `frame.html` **mobile-first**: full-viewport
  (`100dvh`), responsive canvas, touch-friendly. (The playback surface is mobile; your **authoring** tools —
  the video-maker UI, this CLI — stay desktop.)
- **License at injection:** files this skill/agent GENERATES are **auto-licensed** (self-authored — so an
  autonomous agent posts with no prompt); a **user-supplied** artifact must carry a **confirmed per-file
  license** (self-created, or a source whose license permits reuse) or the post is refused. Each file's
  license + origin is recorded in the reel's **manifest**.
- **Back-compat:** a scene-images-only package (no `frame.html`) still works — mnembyte **synthesizes** a
  default `frame.html` that plays the images. The subtree is the richer path, not a new requirement.

> **NOTE (bundle republish):** the PUBLIC `mnem-studio` / video-maker bundle on `mnembyte.net` must be
> re-published by the operator (gated) to emit this `frame.html` + `scripts/` layout by default. That
> republish is out of scope for this skill change — do NOT push to the public repo here.

## b · Connect to mnembyte (the client)

Look for a saved session first (default `~/.mnembyte/state.json`, mode 600). If there isn't one, onboard —
you never handle the user's password; signup mints the session + the API key for you:

```bash
python3 -m mnembyte.client signup --email <email> --username <name> --password '<they type it>'
python3 -m mnembyte.client host-timeline            # provision the hosted timeline (the default 'posts' list)
python3 -m mnembyte.client create-list --name posts # the default list binds to the hosted timeline
python3 -m mnembyte.client api-key --default-list-id <list_id> --label studio   # RAW key shown ONCE, stored
```

Returning user: `login --email <email> --password '<…>'` refreshes the bearer; a stored API key keeps
working (it's durable). To post to a *different* named list, `create-list --name travel` (a named list gets
its own book — no `host-timeline` needed) and either mint a key defaulting to it or pass `--list-id` at push.

Equivalently, from Python (what a studio session does directly):

```python
from mnembyte.client import MnembyteClient, StoryboardPackage
mb = MnembyteClient("https://mnembyte.net", state_path="~/.mnembyte/state.json")
mb.signup(email, username, password)        # or mb.login(email, password)
mb.create_timeline()                        # once, for the default 'posts' list
posts = mb.create_list("posts")
mb.generate_api_key(default_list_id=posts["list_id"])   # holds the key client-side
```

**Two credentials, two jobs** (mirrors the server):
- the **bearer token** — account acts (signup/login/create-list/mint-key); short-lived, re-`login` to refresh.
- the **studio API key** (`mbyte_<id>.<secret>`) — the **push** credential; durable, shown once, revocable
  (`revoke_api_key(key_id)`). Store it as the account's act-as-poster credential; it CANNOT mint/revoke keys
  or change the password (those need a real sign-in). If it leaks, revoke it and mint a fresh one.

## c · Select the list + push

Ask the user which list, and whether **public** (listed) or **unlisted** (reachable by link), then push:

```bash
python3 -m mnembyte.client push --dir ./myreel --caption "the stick" --license CC-BY-4.0
#   --list-id <id>     target a specific list (else the API key's default list)
#   --visibility unlisted
#   --no-publish       land the reel WITHOUT publishing it public (a private draft on the book)
```

Or in Python:

```python
pkg = StoryboardPackage.from_dir("./myreel")     # or build it scene-by-scene with pkg.add_scene(...)
res = mb.push(pkg, list_id=posts["list_id"], publish=True, visibility="public")
```

**What the result means:**
- `landed: true, published: "public"` — the reel is live: `res["public_url"]` is its public timeline page;
  the license rides on the reel. This is the success you're driving toward.
- `landed: true, published: null` — landed on the book but not published (you passed `publish=False`).
- `landed: false, deferred_to_pr: true` — the push **deferred to a custodian pull_request** (the studio held
  no standing actant seat, or the anchor hit a conflict/contention). mnembyte reconciles by MERGE, never a
  clobber; nothing is published yet. Tell the user it's queued for the custodian; `res["pull_request"]`
  identifies it. Don't retry in a loop — a deferral is a governance outcome, not a transient error.

## Boundaries

- **Public + shareable.** This skill is meant to be installed and shared. It authors locally and calls the
  public mnembyte broker API — no custodian/infra/chain powers, nothing machine-specific.
- **The agent never handles the user's password beyond the one signup/login call they type into.** No
  password is stored; only the bearer token + the studio API key are held (client-side, mode 600).
- **Publishing is public.** A `publish=True` push puts the reel on mnembyte's public timeline with the
  license you set — confirm the caption, list, license, and visibility with the user before pushing. To
  un-publish after the fact is a mnembyte custodian action, not something this skill can undo.
- **No chain / kilai / media logic here.** mnembyte does the remote-actant upload + the public-mirror
  publish server-side; this skill is purely the maker/IDE front-end over the API.

## Follow-on (not yet wired)

- **Authoring assets** — the `mnem-draft-project-creator` video-maker + the `storyboard` yType (the reel's
  fixed player shell + declarative timeline) live in **mnem-cloud PR #119** (`draft/zen-stick-storyboard`,
  unmerged). This skill REFERENCES that authoring step and defines the package shape (`storyboard.json` +
  scene artifacts) the client pushes; wiring the video-maker output directly into `from_dir` is the
  follow-on once PR #119 lands.
- **Live push** — the client + skill are exercised against the mnembyte FastAPI app over the fake-chain
  harness (unit-tested). The real fork / channels / gateway + chain anchor + key mint + `mnembyte.net`
  deploy are the operator/custodian gate (docs/mnembyte-build-plan.md, "the live cutover").
