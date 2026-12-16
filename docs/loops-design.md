# loops (PLAT-2) — live screen streaming

**Status: BUILT (engine) 2026-07-05.** The content layer, the media-server stream namespace, and the
headless CLI are offline-green; desktop + mobile faces and the live-deploy are the remaining tracks.
loops is **thirai's live sibling** (thirai = recorded-then-published; loops = live-by-declaration) and
the worked reference app for **mnem-application-creator**. (The engine speaks "stream" — HLS streaming is
the mechanism; loops is the product name.)

> **Naming note (renamed 2026-07-06).** The product was "mnem TV" → "Live" → **"loops"**; the URL is now
> **loops.mnem.com** (the old `live.mnem.com` was released). The rename touched only PRODUCT surfaces — the
> engine mechanism keeps its `stream`/`live*` vocabulary (`content.stream`, `live.m3u8`, `status:"live"`,
> `announce_live`, `live_stream_card`, EP-3 `live-stream`), and the on-chain books remain internally named
> `live-*` (live-accounts / live-directory / live-stream-1) — legacy internal names, not user-visible
> (viewers hit `loops.mnem.com/<book-uuid>/…`). The authoritative name + host now live in the `product` /
> `domain_mapping` registries (see `docs/domain-and-branding-design.md`), keyed on the stable id `PLAT-2`.

## What it is

A dead-simple app to live-stream your Mac screen to a public web page, ~10–20 s behind live, served so
cheaply that any number of viewers costs the same. `loops.mnem.com` is both the platform and a directory
of channels; the niche is coding / "kuri sessions." It ships as a slim desktop download AND as a skill
(headless streaming). Login-with-mnem (Google OAuth), usernames, and billing are a later account track;
v1 stubs auth with the media server's capability key and provisions the stream book manually.

## The insight

**HLS segments are immutable bytes → they ARE content-addressed kuris**, a perfect fit for the existing
content model. So:

- Each `.ts` segment → `blake3://…` of its bytes, pushed live through the media-server gateway to a
  public GCS mirror behind Cloudflare.
- The `.m3u8` playlist is a mutable **projection** (runtime state — "LIVE lives in the instance, not the
  book"), re-authored as segments append, finalized with `#EXT-X-ENDLIST` at stop.
- The durable posterity record is a **`stream_session` yObj**: filed at go-live (`status:"live"`, so a
  ledger entry exists even if the app dies mid-stream), re-filed at stop (`status:"ended"` + the ordered
  segment manifest `[{seq, duration, kuri, path}]`). The whole session is reconstructable from the yObj +
  the content store. yObjs hold logical paths + kuris only — never GCS/CDN URLs (the yettagam hard rule);
  the physical URLs live only in the `.m3u8`.

Anonymous viewers are NOT chain listeners — they see the plaintext HLS mirror the streamer declared public
at go-live (the **EP-3 `live-stream`** egress act, registered next to publisher's EP-1/EP-2). The chain
ACL still governs the book and the optional sealed archive.

## Architecture

```
 broadcaster (desktop / ops/stream.py)          media server (extended)            watchers
   ffmpeg → 4s .ts segments  ──PUT (cap-gated)──▶  /<book>/stream/<sid>/<name>
   authors live.m3u8         ──PUT──────────────▶  content-address .ts (→ kuri)
   files stream_session yObj                       write-through → public GCS mirror
   (content.stream)                                     │
                                                        ▼  Cloudflare (cache by ext)
                                          stream.<apex>/<book>/stream/<sid>/live.m3u8  ──▶ hls.js / native HLS
```

Fan-out: viewers hit `stream.<apex>` (Cloudflare → GCS), never the media server — O(1) origin load in
viewer count. The media server is the authenticated INGEST only.

## The five layers (see mnem-application-creator)

1. **Name + info page** — loops · loops.mnem.com · PLAT-2.
2. **Book type** — `services/content/content/stream.py`: book-local `stream` (directory card, singleton)
   + `stream_session` (per session), date-sharded `/streams/<YYYY-MM>/<DD>/<sid>/` (YFF-3). EP-3 added to
   `content.publisher.EGRESS_POLICIES`.
3. **Ingest** — REAL-TIME: the media-server stream namespace (`vendor/mnem-media-server/src/stream.rs` +
   `http.rs`): `PUT /<book>/stream/*path` (cap-gated write; `.ts` content-addressed + dual-homed into the
   sovereign store), `GET /<book>/stream/*path` (public read, cache/type by extension via `meta_for`). The
   public mirror (`StreamMirror` / `LocalDirMirror`) is a local dir in dev, a gcsfuse-mounted bucket in
   production. Plus the `stream` drain filer for session finalize/archive.
4. **Skill + workspace** — `skills/loops/SKILL.md` + `ops/stream.py` (provision / go-live / stop /
   status / sessions / url). Surface × role: web-watch, desktop-watch, desktop-run in v1; mobile-watch
   fast-follow; mobile-run (ReplayKit) later (the iOS one-share-target rule).
5. **Wire kit** — StreamKit: ffmpeg capture + the segment-push protocol. Desktop in-repo
   (`ops/stream.py` now; a `stream.rs` kernel sidecar for the app); mobile in the external iOS repo.

## Capture (v1, coding-legibility)

`ffmpeg -f avfoundation` screen input → H.264 main, scaled to 1920px wide, 10 fps, ~2500 kbps, no audio;
keyframes aligned to 4 s segment boundaries; EVENT playlist so late joiners scrub back to the start. The
capture is isolated behind "ffmpeg writes .ts files to a dir" so a ScreenCaptureKit helper can swap in
later without touching the push/ingest pipeline.

## Failure behavior

ffmpeg crash → respawn (discontinuity, brief freeze). Network drop → segments buffer on disk, retry;
viewers stall then catch up (completeness over liveness — right for coding). App crash mid-stream →
`live.json` stays live, playlist stalls; the "finalize last session" path re-files the record with ENDLIST.
No server-side reaper in v1.

## Cost

~$10–30/mo for a daily 2 h stream at ~50 viewers: GCS storage + Cloudflare-fronted egress + scale-to-zero
ingest. Per-viewer marginal cost ≈ zero.

## Development loop (deferred features, tracked by metrics)

Directory categorization/search is deliberately NOT built. Capture from day one: session facts live in the
book (`stream_session` durations/titles); viewer demand from Cloudflare analytics + ingest logs. A nightly
rollup files a `stream_metrics` yObj; a monthly review agent (the `mnem-chat-triage` loop pattern) proposes
categorize/search features only when the numbers warrant.

## Accounts, the live directory, and the viewer count (built 2026-07-05)

Three pieces turn the engine into the public **loops.mnem.com** product:

- **Accounts** (`content.account` + `services/loops`): email/password + username sign-in as book yObjs —
  OFF-CHAIN (the `api_participant` lane), so a streamer gets NO chain seat; the ONE operator key does all
  on-chain writes. `stream_account` holds a scrypt password **verifier** (per-account salt + a rotatable
  server pepper mixed into the KDF — a book-dump alone is useless; the string `scrypt$n=..$k=<pepper_id>$
  salt$dk` carries the pepper-id so peppers rotate with dual-verify). Uniqueness (by-username/by-email
  pointer leaves) is a **service-tier invariant** — `book.file` has no compare-and-set, so the single-writer
  sign-in service serializes signup. The streamer WRITE lane is the `api_participant` lane widened with a
  `stream` scope (write-only, scope-bound to the `stream` filer; never a read). Public watching stays
  zero-auth (EP-3).
  - **Recovery + pepper rotation** (built 2026-07-06): `content.account.reset_password` sets a new verifier
    on an existing account — v1 recovery is OPERATOR-run (email is unverified, so there's no email-link
    reset yet). The same primitive drives LAZY PEPPER ROTATION: on a successful login, if the verifier was
    derived under a retired pepper (`verifier_pepper_id` ≠ the active one), the service re-derives it under
    the active pepper with the just-verified password (best-effort, under the signup lock) — so peppers
    rotate with dual-verify and migrate as users log in.
  - **v2 self-custody path** (documented, not built): the model keeps a stable `account_id`, so a streamer
    who should self-custody can later bind to a REAL per-user principal (the "commission a new principal"
    join flow) — trading the single-operator-key blast radius for a chain seat per user. v1's single
    operator key is the accepted tradeoff for a public app; it MUST be Secret-Manager custodied.
- **The live directory** (`content.directory_card`): one `live_stream_card` per stream in a shared
  directory book (announce-live/heartbeat/end from the go-live lifecycle) → "who's live now" is one walk.
  Phantom-live is handled by a freshness window + an active sweep (a crashed go-live never marks ended). The
  public listing is a **rendered projection** (`directory_index_page`), never a public-read book.
- **The viewer count**: the media server's `GET /:book/stream/<sid>/viewers` — poll-as-heartbeat,
  `Cache-Control: no-store` so it bypasses the CDN and reaches origin (the playlist GET is cached → counting
  it reads ~1 regardless of audience). A single-node origin gauge; edge counting is the accurate answer.

## Private / granted streams (discovery layer built 2026-07-06)

A stream card carries a `visibility` — `public` (the default; listed on loops.mnem.com) or `granted` (NOT
publicly listed). `directory_card.list_live` filters to `public` by default (what `directory_index_page`
renders); `include_granted=True` is the AUTHORIZED listing. `ops/stream.py go-live --private` announces a
stream as granted. This is DISCOVERY privacy — a granted stream is unlisted, not yet byte-private.

**Byte-level privacy — go-live pipeline built 2026-07-06.** True "only granted listeners can watch": encrypt
the segments (standard HLS AES-128 `#EXT-X-KEY`, so hls.js decrypts natively) and serve the ciphertext
capless (media-server GET unchanged — useless without the key). The key is **derived from the book content
key + session id** (`hls_key_from_content_key`, blake3 KDF) — the **key-delivery-FREE** design: a granted
listener already holds the book content key (via the read grant), so it derives the SAME key client-side.
A non-granted viewer has no content key → can't derive it → the ciphertext stays private. (A random-key +
`keywrap`-sealed path also exists for keys independent of the book key.)
- **Built + tested** (`content.hls_crypto`): `hls_key_from_content_key` (per-session, deterministic),
  `encrypt_segment`/`decrypt_segment` (AES-128-CBC, IV = seq), `ext_x_key_line`, and the key seals via
  `keywrap`. `ops/stream.py hls_playlist(key_line=…)` emits `#EXT-X-KEY`; **`go-live --private`** derives the
  key, encrypts each segment before PUT, and announces the stream `granted` (unlisted). A PUBLIC stream
  stays plaintext (EP-3) — encryption is only for `granted`.
- **Remaining (client, un-runnable from here):** the granted-listener watch is the **authenticated mnem
  client** (it holds the book content key) — a hls.js **key-loader** that intercepts the `mnem-hls://…`
  `#EXT-X-KEY` URI, derives the key via `hls_key_from_content_key`, and hands it to the player. Not a public
  HTML page (embedding the content key would defeat the privacy). Documented for the desktop/client track.

## Later

Mobile watch (external iOS) → mobile broadcast (ReplayKit) · sealed-archive default-on + retention GC ·
signed-URL direct-to-GCS ingest · metrics rollup + review agent · `services/loops` `provision_stream`/`live_app`
edge wiring + OAuth / username syndication + billing · v2 self-custody (per-user principal) · granted-tier
(non-public) streams via the media-server capability gate · edge-accurate viewer counting · LL-HLS / WebRTC.
