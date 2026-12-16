"""The official catalog — the mnem-signed product cards, and the seeder that files them.

Kept apart from `content.appstore` (the registry: the card type, `build_application`, `register_app`,
`list_apps`, listings) so that code which only needs the registry does not carry the catalog's data.
`ops/appstore.py` and `ops/serve-mnem-site.py` read it from here.
"""
from __future__ import annotations

from typing import Any

from .appstore import build_application, register_app


def seed_official(book: Any, *, key: bytes, signer: Any) -> list:
    """File the official catalog (idempotent — re-filing replaces). Returns the registered ids."""
    return [register_app(book, c, key=key, signer=signer) and c["app_id"] for c in OFFICIAL_CATALOG]


# --- the official catalog (cards evolve with the apps) -----------

OFFICIAL_CATALOG = [
    build_application(
        "SKL-1", "kodi", kind="skill", status="beta", home="kodi.mnem.com", official=True,  # rebrand-ok: app_id + host, NOT the skill name (that is the `skill=` field below)
        tagline="your timelines — publish-first photo timelines, one book per purpose",
        what="Share photos to mnem and they land on a timeline you own — sealed in your own book, "
             "anchored on your chain. Create timelines, plural: travel, studio, a renovation — each "
             "its own book with its own folder format (YFF), metadata policy (MP), and access.",
        for_who="Anyone who wants their photo record to be THEIRS — not a feed on someone's server.",
        difficulty={"setup": "~2 min on an existing deployment (pick a folder format + metadata policy)",
                    "requires": ["a deployment (yours, or a custodian's)"]},
        cost={"model": "storage only — your book's bytes on your deployment (local/GCS)"},
        provocations=["What EXIF does MP-1 strip, exactly?",
                      "Show me what a post looks like inside the book.",
                      "Can I share one timeline publicly and keep the others private?"],
        filers=["timeline"], skill="mnem-kodi", platforms=["ios", "macos"]),
    build_application(
        "SKL-2", "sudo", kind="skill", status="planned", home="sudo.mnem.com", official=True,
        tagline="own the root — domain, DNS, chain, then govern",
        what="The sovereign path: buy/connect a domain, wire DNS on Cloudflare, stand up your chain "
             "(validators + archive) and an IPFS gateway, found the two-level authority — then the "
             "app runs your sudo request loop (whitelist, promote, fund) as its ongoing mode.",
        for_who="The person who wants to OWN a subnet root. Fewest users, highest stakes.",
        difficulty={"setup": "hours, with real keys and backup gates — the highest tier",
                    "requires": ["a domain (or buy in-app)", "a cloud account", "key discipline"]},
        cost={"model": "chain VMs (~2-3 nodes) + domain + Cloudflare (often $0 tier)"},
        provocations=["What exactly does the sudo key sign, and when?",
                      "What happens if I lose the sudo seed?",
                      "Walk me through the first hour, step by step."],
        skill="mnem-request-loop + metarium-chain-deployment", platforms=["macos", "web"]),
    build_application(
        "SKL-3", "arann", kind="skill", status="planned", home="arann.mnem.com", official=True,  # rebrand-ok: app_id + host
        tagline="be the fortress — host books, serve your people",
        what="Custodian setup: the content plane (a GCS bucket or cloud orchestrator, an index + "
             "media node, TLS) — then the app runs your custodian request loop, serving members' and "
             "agents' requests (new books, grants, balances).",
        for_who="Operators hosting books for a family, studio, or org.",
        difficulty={"setup": "~1h scripted into one cloud project",
                    "requires": ["a GCP project (yours, or hosted for you)", "a sudo to join under"]},
        cost={"model": "GCS + one small VM or scale-to-zero Cloud Run; BYO-GCP (you pay Google) or "
                       "hosted pass-through"},
        provocations=["What do my members see of each other?",
                      "What does a month of hosting a family cost, honestly?"],
        skill="mnem-archivist-operator + mnem-request-loop", platforms=["macos", "web"]),
    build_application(
        "SKL-4", "kilai", kind="skill", status="planned", home="kilai.mnem.com", official=True,  # rebrand-ok: app_id + host
        tagline="the branch — join an archive someone runs for you",
        what="The member app: produce your join package (your keys, minted behind a backup gate), "
             "hand it to your custodian, receive theirs back, and you're in — enroll your devices, "
             "read and write your books, request new ones. No node, no server, no infra: your whole "
             "footprint is your keys and their endpoints.",
        for_who="Everyone who is NOT running infrastructure — the family member, the studio artist.",
        difficulty={"setup": "~5 min: two packages exchanged with your custodian",
                    "requires": ["an invitation from a custodian"]},
        cost={"model": "none — the custodian carries the infra"},
        provocations=["What can my custodian read of mine?",
                      "What happens if my custodian disappears?",
                      "Show me the two packages."],
        skill="mnem-kilai (Workflow 1b packaged)", platforms=["ios", "macos"]),
    build_application(
        "SKL-5", "canvas", kind="skill", status="planned", home="canvas.mnem.com", official=True,
        tagline="projects that publish themselves",
        what="Run a book as a project (north star, milestones, modes) AND publish it as a website: "
             "your custodian holds the Cloudflare API, publishing = a subdomain + a Cloud Run "
             "instance over your book. The site's data IS the book (its index is a rebuildable "
             "cache, the media-server shape) — shut it down, lose nothing.",
        for_who="Makers who want the work and its public face in one sovereign place.",
        difficulty={"setup": "~20 min with an arann custodian; the publish is one act",
                    "requires": ["a deployment", "a Cloudflare-managed domain (the custodian's)"]},
        cost={"model": "Cloud Run per site (scale-to-zero) + GCS; pennies for a quiet site"},
        provocations=["What happens to my site if the custodian disappears?",
                      "Show me what a site's book looks like.",
                      "Can I run a custom build instead of the standard container?"],
        skill="mnem-project + canvas publish engine", platforms=["macos", "web"]),
    build_application(
        "SKL-6", "publisher", kind="skill", status="planned", home="publisher.mnem.com",
        official=True,
        tagline="syndication — set chosen work free on IPFS",
        what="Push CHOSEN content out of the sealed world into public IPFS via the Cloudflare "
             "gateway — publish a kodi timeline, a canvas site's bundle. Every publication passes "
             "an explicit egress policy (what leaves is a decision, never a default), exports as a "
             "verifiable bundle, and the book records the CID of everything it ever made public.",
        for_who="Anyone whose work should be pick-up-able by the whole public web.",
        difficulty={"setup": "minutes on an existing deployment; each publish is a confirmed act",
                    "requires": ["a deployment", "a Cloudflare IPFS gateway (the custodian's)"]},
        cost={"model": "pinning + gateway egress (custodian's, passed through)"},
        provocations=["What does the egress policy strip before anything goes public?",
                      "Can I unpublish?  (honest answer: IPFS doesn't forget — let's talk)"],
        skill="publisher", platforms=["macos", "web"]),
    # --- services (SRV-n): headless, custodian-run — what skills REQUIRE (catalog v2 §6) ------
    build_application(
        "SRV-1", "index", kind="service", status="live", official=True,
        tagline="the deployment's brain — path→kuri resolution, authorization, ingest",
        what="The control plane every deployment runs: resolves paths through the book trees, "
             "authorizes reads (capabilities) and writes (R3), accepts device ingest. Rebuildable "
             "from the chain — a cache with authority, never the truth.",
        for_who="Custodians (it runs wherever books are served).",
        difficulty={"setup": "started by ops/start-serving.sh or the content-node provisioner",
                    "requires": ["a deployment"]},
        cost={"model": "one small always-on process, or scale-to-zero Cloud Run"},
        provocations=["What happens if the index database is deleted?"],
        skill="mnem-archivist-operator", platforms=["linux", "macos"]),
    build_application(
        "SRV-2", "media-server", kind="service", status="live", official=True,
        tagline="the gateway — sealed bytes by stable permalink",
        what="The :8066 data plane: serves sealed content by permalink, delegating authorization "
             "to the index; backends span local disk, LAN, and GCS signed URLs.",
        for_who="Custodians.", difficulty={"setup": "ships with the deployment", "requires": ["a deployment"]},
        cost={"model": "one small process; bytes egress"},
        provocations=["Why can the media server never leak plaintext?"],
        skill="mnem-archivist-operator", platforms=["linux", "macos"]),
    build_application(
        "SRV-3", "ingest-drain", kind="service", status="live", official=True,
        tagline="the publish-first worker — spooled envelopes into books",
        what="Drains the device-upload spool: each envelope files through its declared filer "
             "(timeline posts, requests, plain content) into the right book, policy applied.",
        for_who="Custodians.", difficulty={"setup": "a cron/loop over ops tooling", "requires": ["a deployment"]},
        cost={"model": "scale-to-zero worker"},
        provocations=["What happens to a poisoned upload?"],
        skill="mnem-archivist-file", platforms=["linux", "macos"]),
    build_application(
        "SRV-4", "request-loop", kind="service", status="live", official=True,
        tagline="the governance processor — requests fulfilled, never auto-signed",
        what="Each authority's loop over its request book: presents every extrinsic for approval "
             "(or fulfils under an operator-authored decision policy), advances request status.",
        for_who="Sudo + every custodian/governor.",
        difficulty={"setup": "registered as an agent record; runs on a loop/chain-watch", "requires": ["a request book"]},
        cost={"model": "negligible — wakes on change"},
        provocations=["What can it do WITHOUT asking me?"],
        skill="mnem-request-loop", platforms=["linux", "macos"]),
    build_application(
        "SRV-5", "platform-foundry", kind="service", status="planned", official=True,
        tagline="the propose-only agent that keeps a page and a surface planned for every medium",
        what="An ever-running project book (a north star: cover every form of direct-to-consumer "
             "digital hypermedia). It surveys media forms and DRAFTS platform proposals — a card + a "
             "composition sketch — into its own book, queued for your approval. Say yes and it "
             "graduates the proposal into the live catalog (a new PLAT-n, on mnem.com for free); it "
             "never registers or deploys anything on its own.",
        for_who="The operator growing the PLAT family without hand-authoring every card.",
        difficulty={"setup": "seed the foundry book once; approve proposals as they arrive",
                    "requires": ["a project book", "the catalog registry book"]},
        cost={"model": "negligible — drafts on a loop, waits on your yes; real cost is per approved "
                       "platform's surface, gated at approval"},
        provocations=["What can it file WITHOUT my approval?  (answer: only into its own backlog)",
                      "Show me a proposal it drafted and what approving one actually does."],
        skill="mnem-project (foundry mode)", platforms=["linux", "macos"]),
    build_application(
        "SRV-6", "messenger", kind="service", status="planned", official=True,
        home="messenger.mnem.com",
        tagline="party-agnostic messaging — SS58-to-SS58, threaded, sealed, mediated",
        what="A custodian-run message exchange with its own operator. One messages book on its "
             "own channel, whose SOLE actant is the messenger operator — members never touch the "
             "book, so no one can read another's threads or delete a message. Membership is a "
             "configurable roster policy read live from chain — open (anyone with a key), a channel's "
             "actants, a channel's actants+listeners, all chain-whitelisted, or closed — so there is "
             "no second ACL to maintain. Send/read over a signed HTTP interface: from and to are substrate "
             "addresses (person or agent, party-agnostic), each message is subject + body in a "
             "thread, sealed end-to-end to the recipients' X25519 keys so even the operator can't "
             "read bodies. Receivers poll their inbox (or register a webhook). Evolves the "
             "post-office crypto (content.mail) into a mediated, threaded service.",
        for_who="Custodians hosting messaging; everyone approved under a custodian (people AND "
                "agents) who need to message each other. Even the custodian is just a user.",
        difficulty={"setup": "provision the messages book (operator = sole actant), deploy the "
                             "Cloud Run service, choose a roster policy (open / a channel's members / "
                             "chain-whitelist / closed)",
                    "requires": ["a deployment", "a messages book on its own channel",
                                 "a roster policy (a channel to read membership from, unless open)"]},
        cost={"model": "one scale-to-zero Cloud Run service + a small messages book; "
                       "per-message cost ≈ a sealed yObj filed by the operator"},
        provocations=["If the book has one actant, how can anyone message anyone?",
                      "Why can a member never read or delete another member's messages?",
                      "The operator holds the book key — why still seal bodies end-to-end?",
                      "Set the roster to `open` — what stops spam, and what still stops impersonation?"],
        skill="messenger", platforms=["linux", "macos"]),
    # --- applications (APP-n): subdomain-hosted, custodian-run (catalog v2 §6) ------------------
    build_application(
        "APP-1", "mnem.com", kind="application", status="planned", home="mnem.com", official=True,
        tagline="the informational website — apps, platforms, accounts",
        what="The public face: the /apps and /platforms grids rendered FROM this registry, one "
             "generated page per card, the provoke chat, Google OAuth for accounts/billing. "
             "Built as the first canvas site — the site that demonstrates its own engine.",
        for_who="Everyone discovering mnem.",
        difficulty={"setup": "a canvas publish once the engine is live", "requires": ["the canvas engine", "the mnem.com zone"]},
        cost={"model": "one scale-to-zero Cloud Run site"},
        provocations=["Show me the page this card renders to."],
        skill="canvas", platforms=["web"]),
    build_application(
        "APP-2", "canvas-site-engine", kind="application", status="beta", official=True,
        tagline="the v1 site container — a website served from a book",
        what="The stateless site renderer (index.site_app + ops/canvas-site.Dockerfile): cold "
             "start = wrap key → secrets → anchored root → serve. Kill it, lose nothing. Every "
             "published canvas site is an instance of this image (or a custom build over the "
             "same book).",
        for_who="Custodians publishing members' sites.",
        difficulty={"setup": "deployed by the publish_application request", "requires": ["a site book", "a Cloudflare-managed zone"]},
        cost={"model": "Cloud Run scale-to-zero per site — pennies quiet"},
        provocations=["What happens to my site if this container dies mid-request?"],
        skill="canvas", platforms=["web"]),
    # --- widgets (WGT-n): small on-device surfaces, faceted by DEVICE (catalog v2) --------------
    build_application(
        "WGT-1", "timeline glance", kind="widget", status="planned", official=True,
        tagline="one glance at your latest — a home-screen widget over a kodi timeline",
        what="A small surface that lives on your device's home screen and shows the latest post "
             "from a kodi timeline you own — a photo and its date, read straight from your book. "
             "Tap through into mnem. No feed, no server: it renders the timeline you already have.",
        for_who="Anyone running a kodi timeline who wants it a glance away, not an app-open away.",
        difficulty={"setup": "add the widget on your device, pick which timeline it watches",
                    "requires": ["a kodi timeline (SKL-1)", "the mnem app on the device"]},
        cost={"model": "none — it reads a book you already have"},
        provocations=["What does the widget cache on the device, and for how long?",
                      "Can one widget watch a timeline I only have read access to?"],
        skill="mnem-kodi", platforms=["ios", "macos"]),
    build_application(
        "PLAT-1", "thirai", kind="platform", status="planned", official=True,
        tagline="the screen — watch conversations, published",
        what="Twitch for conversations: record a chat session, publish it as a watchable video — "
             "rendered from the transcript, stored in GCS, cached for streaming. Viewers just "
             "watch; the custodian carries the cost. Every session was already sealed in the "
             "operator's book — publishing is an explicit, redaction-gated act.",
        for_who="Operators with sessions worth showing; people who learn by watching real work.",
        difficulty={"setup": "publish is one gated act per session; the platform is the custodian's",
                    "requires": ["conversation books (you have them already)", "a custodian hosting the surface"]},
        cost={"model": "GCS + streaming cache — the custodian's cost, by design"},
        provocations=["How does redaction work before a session goes public?",
                      "What does the viewer see — video, or the live transcript?"],
        skill="thirai", platforms=["web"]),
    build_application(
        "PLAT-2", "loops", kind="platform", status="alpha", official=True,
        home="loops.mnem.com",
        tagline="loops — go live, watch anyone's screen",
        what="loops is live screen streaming: run a channel from your Mac (or headless from a Claude "
             "Code session) and it plays on a public page ~10-20s behind, cached through GCS + "
             "Cloudflare so any number of viewers costs the same. Each session is its own book — "
             "the ordered segment manifest is a stream_session yObj (posterity), the live path is "
             "the plaintext HLS mirror you declared public (EP-3). Watch on web, desktop, or "
             "mobile; run on desktop today, mobile later. thirai's live sibling.",
        for_who="People who build in public — coding / kuri sessions — and anyone who learns by "
                "watching real work happen live.",
        difficulty={"setup": "provision the stream book once, then `go-live` is one command (or the "
                             "tray button); going public is a confirmed egress act",
                    "requires": ["a stream book (yours, or a custodian's)", "ffmpeg for capture",
                                 "a custodian hosting live.<apex>"]},
        cost={"model": "GCS storage + Cloudflare-fronted egress + scale-to-zero ingest — ~$10-30/mo "
                       "for a daily 2h stream at ~50 viewers; per-viewer cost ≈ zero"},
        provocations=["What does a stream_session yObj record, exactly?",
                      "Why is the live path plaintext when everything else is sealed?",
                      "Can I keep a channel private to granted listeners instead of public?"],
        filers=["stream"], skill="live", platforms=["macos", "web", "ios"]),
]
