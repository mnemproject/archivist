# Timeline app — design

**Status: content layer BUILT (2026-07-03)** — `content/timeline.py` (the app over a TreeBook),
`content/yff.py` (the YFF registry), `content/metadata_policy.py` (the MP registry + enforcement),
`content/media_meta.py` (extended: still-image frame tags), tests in `tests/test_timeline.py`.
The iOS share extension + uploader remain future work (separate repo).

The mnem Timeline app — **product name: kodi**, home **kodi.mnem.com** (SKL-1 in the mnem
application pattern, `docs/mnem-application-pattern.md`): a personal, publish-first photo timeline.
Each operator's timeline is its **own mnembook** — not a shared feed. This is the default in-mnem app
when images are selected and uploaded from a phone.

## Principles

1. **Publish-first.** Filing into your own timeline book IS the publish. There is no "draft →
   moderate → distribute" pipeline in the critical path. Broadcasting to others is a *later, separate
   layer* — architecturally it is just granting listeners on the timeline book's channel (the ACL
   model already supports it), or a future bridge that mirrors the book outward. This is the same
   separation AT Protocol makes between your Personal Data Server (source of truth) and the
   relays/app-views that consume it.
2. **The user owns the metadata decision.** The system can read everything a photo carries (EXIF /
   IPTC / XMP — shot-on, lens, GPS, software, serials). What is *kept* is chosen by the user through a
   named **metadata policy** (MP-n registry below), applied at ingest. Stripping is real — the sealed
   bytes are re-encoded without the stripped tags — not just hidden in the UI.
3. **The folder structure is chosen at timeline start**, from a numbered registry of **folder-saving
   styles (YFF-n)**, sized by the user's expected posting frequency. Registered numbers give us a
   shared vocabulary: something to reference, choose from, and (for anti-patterns) explicitly avoid.
4. **Standard protocols wherever possible** — yettagam standard yTypes for the objects, EXIF/IPTC/XMP
   as the metadata namespaces policies operate on, and AT Protocol lexicon alignment kept in view for
   the future broadcast layer.

## The timeline book

A timeline is a `TreeBook` on its own channel, provisioned like any book (mnem-archivist-operator),
anchored by its `root_kuri` via the lazy chain drainer. One operator can run several timelines
(personal, studio, travel), each its own book. Nothing here changes the chain runtime.

**Timeline is ONE book type, not a mandatory write surface.** YFF (folder format) and MP (metadata
policy) are general layers usable by any book, and the publish-first device ingest (spool + actant-gated
upload + drain) IS generic — `content.inbox` + the index's `POST /books/{book}/ingest`; *any* book is
written the same way. Timeline is simply one consumer, distinguished by its ingest *filer* (apply MP →
build `timeline_post` yObjs → YFF shard). Nothing requires an operator to model non-timeline content as
a timeline. See `docs/generic-ingress-plan.md`.

```
<timeline-book>/
  timeline.yobj                # timeline_manifest (singleton): YFF choice, default MP, start
  posts/
    W2950/                     # shard per the registered YFF (YFF-1 shown)
      <post-id>/               # one post = one folder (a /ytypes/list/ yObj)
        post.yobj              # timeline_post leaf
         01.<name>.yobj        # /ytypes/image/ leaf per photo (bytes sealed, kuri-addressed)
        ...
```

Post ordering inside a shard is by `posted_at`; the post-id is `<posted_at-compact>-<short-uuid>` so
lexical order ≈ time order and the resumable shard-pruning cursor pattern applies unchanged.

## yTypes

Photos are **standard `/ytypes/image/`** yObjs (dimensions + thumbnail required) — no custom type
needed for the media itself. Three custom types, **book-local first** (mnem-project's
`book_local_types`), graduating to yettagam.net via YIP once proven:

| yType | inherits | purpose |
|---|---|---|
| `timeline_post` | `/ytypes/base/` | one post: `posted_at` (user-chosen — choosing the time is a first-class act, defaulting to EXIF capture time), optional `caption`, `policy` (MP id actually applied), `graph` edges to its image yObjs |
| `timeline_manifest` | `/ytypes/base/` | singleton per book: `yff` (registered format id), `default_policy` (MP id), `expected_frequency`, `format_epochs` (see YFF migration) |
| `metadata_policy` | `/ytypes/base/` | a registered MP template: ordered keep/strip rules over metadata namespaces (`exif.gps.*`, `exif.camera.*`, `exif.datetime.*`, `iptc.*`, `xmp.*`), default-deny or default-allow |

All three go through the one write gate (`make_yobj` / `validate_yobj` in `content/`), like every
other yObj. Demo yObjs must validate before the types are trusted (design checklist rule 3).

## MP — metadata policy registry (numbered)

The user picks per-timeline (manifest default) and can override per-post. Registered templates:

| id | name | keeps | strips |
|---|---|---|---|
| **MP-1** | personal | capture datetime, camera make/model, orientation | GPS, serials, software/edit history, embedded thumbnails |
| **MP-2** | archive-detailed | **everything** — full EXIF/IPTC/XMP preserved in `extra_metadata` AND bytes untouched | nothing |
| **MP-3** | no-location | everything except location | GPS + IPTC/XMP location fields |
| **MP-4** | no-metadata | dimensions + user-chosen `posted_at` only (in the yObj, not the bytes) | all embedded metadata |

Two enforcement surfaces, both mandatory (as built):

1. **bytes** — any policy that strips at all seals **fully cleaned** bytes: lossless chunk/segment
   surgery for stills (PNG drops tEXt/zTXt/iTXt/eXIf/tIME chunks, JPEG drops APP1/APP13/COM
   segments — pixels never re-encoded), ffmpeg `-map_metadata -1` stream copy for containers.
   Embedded metadata is all-or-nothing in the bytes (selective in-byte editing would mean marker
   rewriting for marginal gain); only MP-2 seals originals verbatim.
2. **yObj** — the policy-KEPT tags live on the `timeline_post` item envelopes (`kept_metadata`),
   which is the queryable metadata surface anyway. Extraction reads the ORIGINAL bytes first
   (ffprobe format + stream + first-frame tags — frame tags are where still-image metadata
   surfaces), then filters to the kept namespaces.

Enforcement happens **in the ingest processor at processing time and is re-checked at filing** —
never trusted from the client or from template authoring alone (the x:enum lesson: closed-vocab
walls hold only if re-checked at decision time). MP-2 is the only policy where original bytes are
sealed verbatim.

**Ingest-strip vs egress-strip.** The archival instinct (and C2PA prior art) says "retain everything
at ingest, strip at share time" — that maximizes preservation. mnem deliberately gives the user both
knobs: **MP at ingest governs what is ever stored** (a user who chooses no-location means the GPS
never touches the book — sovereignty over one's own archive), and a **second, independent redaction
policy will live in the future broadcast layer** (what leaves the book when sharing). Users who want
the archival property simply pick MP-2 and rely on egress policy later. Field naming for kept
metadata should follow the C2PA assertion vocabularies (`stds.exif`, `stds.iptc.photo-metadata`) so
kept facts are interoperable, and MP-2 preserves any embedded C2PA manifest verbatim.

## YFF — yettagam folder format registry (numbered saving styles)

**YFF is NOT timeline-specific** — it retro-registers the folder-saving styles the deployment
already uses everywhere (`conversations/` and `requests/` are date-sharded, `principals/` /
`addresses/` are hash-prefix-sharded, uploads use the `W<n>` week shard). The registry gives those
existing house patterns stable numbers so any book design can reference, choose, or avoid one by id.
The timeline app is simply the first place the *user* picks a YFF explicitly (at timeline start,
from expected frequency; recorded in the manifest):

| id | name | layout | fits | existing users / verdict |
|---|---|---|---|---|
| **YFF-0** | flat | `<folder>/<id>/` | bounded sets only | **registered anti-pattern** for anything that grows — O(N) folder list; every add rewrites it (the `requests/` flat-then-retrofit lesson) |
| **YFF-1** | weekly | `<folder>/W<week>/<id>/` (week number from unix epoch) | ≤ ~10 adds/week | the `inbox`/`files`/`objects` upload convention; **default for a personal timeline** |
| **YFF-2** | monthly | `<folder>/<YYYY-MM>/<id>/` | ≤ ~10/month, sparse | |
| **YFF-3** | daily | `<folder>/<YYYY-MM>/<DD>/<id>/` | high-volume, append-heavy, loop-processed | `conversations/`, `requests/` (the shard-pruning-cursor books) |
| **YFF-4** | hash-prefix | `<folder>/<aa>/<bb>/<id>/` (blake3 of key) | keyed/random access, no time order | `principals/`, `addresses/`; not for timelines |

Registration mechanics: a `folder_format` yType; each YFF is a yObj filed in the deployment's
registry (and proposed upstream via YIP so numbers are global, not per-deployment). **Migration
rule:** a live timeline never retrofits shards. Switching styles appends a `format_epochs` entry to
the manifest (`{yff, from_week}`); old shards stay readable under the old style, new posts use the new
one.

## iOS ingest pipeline (Instagram-shaped, publish-first)

1. **Share extension.** Photos app → select N photos → Share → **mnem**. Extension sheet: pick
   timeline (book), confirm/override **time** (`posted_at`, defaulted from EXIF capture time),
   confirm/override **policy** (manifest default), optional caption. One tap posts.
2. **Spool, return instantly.** The extension writes originals + a post manifest to the app-group
   outbox spool and dismisses. Offline-safe; publish-first means the user is done here.
3. **Upload.** The app's uploader drains the spool to the deployment's `inbox/W<n>/` (actant-write
   via the index/media-server API; the phone's principal is an actant on the timeline channel only).
4. **Process (async worker).** Extract full metadata → **apply the MP policy** (strip bytes,
   filter `extra_metadata`) → thumbnail → build `/ytypes/image/` yObjs → build `timeline_post` →
   validate everything → file into the YFF shard → cascade to `root_kuri`.
5. **Anchor lazily.** The chain drainer anchors the new `root_kuri` on the timeline channel
   (durable queue, idempotent, retry-with-backoff — chain down ≠ post fails).

While a post is processing, its folder holds a schema-valid `/ytypes/base/` placeholder per the
pending-extraction rule, regenerated when extraction completes.

## Protocol alignment (Bluesky / AT Protocol) — researched 2026-07-03

The synergy is structural, not cosmetic — atproto independently arrived at the same core: a signed
root over a content-addressed tree of JSON records + hash-referenced blobs, publish-first with
broadcast as a thin read-only sync surface. Adopt its **envelopes and seams**; keep mnem's
differentiators (chain-anchored ACL/ordering, semantic folder trees, user-held metadata policy).

- **PDS repo ↔ timeline book.** An atproto repo is a Merkle Search Tree of dag-CBOR records
  (CIDv1/SHA-256), collapsed to one root CID and signed in a commit
  `{did, data, rev, sig}` ([repo spec](https://atproto.com/specs/repository)). The timeline book is
  a list-yObj tree, blake3-kuri-addressed, root anchored on-chain. Same shape, different Merkle —
  and the chain anchor gives ordering + ACL that atproto lacks natively. **Adopt:** the commit
  envelope discipline (monotonic `rev`, signed root) — our commit yType + root_kuri already are
  this — and a CAR-style root-first verifiable export bundle for takeout (beats Mastodon's
  unverifiable tarball).
- **Lexicon ↔ yType.** Same move: versioned, namespaced record schemas. `app.bsky.feed.post`
  carries user-asserted `createdAt` (distinct from the sort key) and `embed.images` with per-image
  `{alt, aspectRatio, image: {ref, mimeType, size}}` blob envelopes. **Adopt:** (a) `posted_at` ↔
  `createdAt` separation from the sort key — atproto's TID rkeys are sortable-time ids exactly like
  our `<posted_at-compact>-<short-uuid>` post-ids, and the spec's own caveat applies: the id is the
  sort key, `posted_at` is the asserted truth; (b) the blob-ref envelope — the image yObj should
  denormalize `mime_type`, `size`, `aspect_ratio`, `alt` alongside the kuri so a timeline renders
  without fetching bytes; (c) keep `timeline_post` losslessly mappable to `app.bsky.feed.post`
  (caption ↔ text, image edges ↔ embeds, 4-image/1MB limits noted as bridge constraints, not ours).
- **Publish-first-then-broadcast** is exactly atproto's PDS → relay/firehose → AppView split, and
  the lesson is how *thin* the broadcast surface is: `com.atproto.sync.getRepo` (whole repo as one
  CAR), `getBlob` (bytes by digest), `subscribeRepos` (commit-diff stream), plus a resolvable DID.
  **Adopt as seams:** design the gateway so tree-at-root export, bytes-by-kuri (already the media
  server), and a commit stream keyed by root_kuri anchors exist as clean interfaces even while
  unimplemented; `did:web` is the natural future identity shim over chain keys. Broadcast, when it
  comes: (a) chain-native listener grants, or (b) an atproto bridge — neither is blocked today.
- **Metadata prior art.** Bluesky strips EXIF **at the CDN/serving layer** (imgproxy), not in the
  repo — the original uploaded bytes remain fetchable via `sync.getBlob`, and clients are expected
  to sanitize pre-upload. There is no user knob, and photographers losing IPTC attribution is an
  open complaint. The MP registry is the generalization both camps need: the user holds the knob,
  and stripping is real (applied to the sealed bytes), not cosmetic. C2PA content credentials
  (signed `stds.exif` / `stds.iptc.photo-metadata` assertions bound to the content hash) are the
  interop vocabulary for whatever a policy keeps.
- **Frequency → layout prior art: none exists.** atproto made layout frequency-agnostic (hashed MST
  keys); Perkeep went pure content-addressed blobs + signed claims. The YFF registry is genuinely
  novel — the transferable rule is: pick shard granularity to keep folder lists at tens-to-hundreds
  of entries at the expected cadence, and encode it as a per-book parameter (the manifest).

## Design checklist verdict

1. Standard type first — ✅ photos are `/ytypes/image/`; only the three genuinely-new types are custom.
2. Inheritance — ✅ all three inherit `/ytypes/base/` directly; validate against the meta-schema.
3. Demo yObjs — ⬜ to be authored with the book-local type definitions (implementation step 1).
4. Logical paths only — ✅ nothing physical in any yObj; spool/upload paths are worker-side only.
5. LBFS — ✅ folders are `/ytypes/list/`, files-xor-folders, inbox week-shard respected.
6. Overwrite/placeholder rules — ✅ posts are append-only; placeholder during extraction.
7. **Growth** — ✅ the whole point of YFF: the posts folder is sharded on day one, YFF-0 flat is a
   registered anti-pattern, post-ids are cursor-friendly.

## Implementation order

1. ✅ Book-local yTypes (`timeline_post`, `timeline_manifest`) defined in `/.ytypes/`, validated
   through the one gate (`content/timeline.py`; policies are registry constants in
   `content/metadata_policy.py` — policy-as-yObj deferred until policies become user-authorable).
2. ✅ MP engine (`content/metadata_policy.py`): tag classification into six namespaces, `apply` at
   ingest, `assert_compliant` re-check at filing, lossless `clean_bytes`. Frame-tag extraction for
   stills added to `content/media_meta.py` (every book's image ingest now captures embedded
   metadata — the "maximum metadata" requirement).
3. ✅ YFF registry (`content/yff.py`: styles 0–4, YFF-0 refused for growth, `choose()` by expected
   frequency) + manifest-driven shard routing with `format_epochs` (`switch_format` — never
   retrofits; backdated posts route by `posted_at`).
4. ✅ Timeline flow: `start_timeline` (closed-vocab YFF/MP checks) → `post` (N photos, policy
   applied, `posted_at` user-chosen or capture-time default, sortable post-id, `ingest_many` batch)
   → `read_timeline` (posted_at order). Tests: `tests/test_timeline.py` (11).
5. ✅ Operator flow: `ops/timeline.py` (`formats`/`policies` print the registries to choose from;
   `start`/`post`/`read`/`switch-format` over a deployment book via the stack, env-wired like
   `ops/save-conversation.py`). Skill routing added to mnem-archivist-file ("post to my timeline").
   Tests: `tests/test_timeline_ops.py`.
6. ✅ The device ingest path, both sides:
   - **Server**: `content/timeline_inbox.py` (crash-safe week-sharded spool + `process_pending`
     drain worker — publish-first ack, one bad post never blocks the queue, failed bytes kept for
     retry); `index/uploads.py` (`POST /timeline/{book}/posts` → 202 + ticket, `GET …/{ticket}`
     poll) with R3 WRITE auth — device key + delegation, verified against the channel's on-chain
     ACTANT set, and the token's kuri bound to the blake3 of the canonical payload (a signature
     can't be replayed onto different photos). Opt-in wiring: `IndexConfig.timeline_spool_dir`.
     `ops/timeline.py drain` processes the spool into the book. Tests: `test_timeline_inbox.py`,
     `test_uploads.py`, `test_timeline_ops.py::test_drain…`.
   - **Client**: the sibling repo `mnem-timeline-ios` — `MnemTimelineKit` (SwiftPM, `swift test`
     green on macOS): canonical JSON byte-identical to `content.tree.canonical_json` (fixture-
     verified), `reqauth`-compatible ed25519 signing (Python↔CryptoKit cross-verified), the wire
     client (BLAKE3 hasher injected), and the on-device app-group outbox. Share-extension +
     app targets scaffolded (XcodeGen `project.yml`); HEIC→JPEG conversion happens in the
     extension WITH EXIF preserved, so the server-side MP policy governs the tags.
7. ⬜ Later: broadcast layer (listener grants first; atproto bridge if/when wanted). The remaining
   iOS work is product surface (enrollment QR flow, compose sheet with time/policy pickers,
   timeline view over media-server permalinks), not protocol.
