# mnem-media-server

The content **gateway** for the mnem archiving system. One stable surface — the canonical permalink
`http://localhost:8066/<bookUUID>/objects/<path>` — over pluggable backends. Given an authorized
`kuri`, it locates the bytes and either **serves** them (local / LAN) or **redirects** to them (a
signed GCS URL), so the permalink (and its QR) stay stable while the bytes migrate local ↔ LAN ↔ GCS.

This is the consolidation target for the existing `yettagam-media-server` and `portkey-mediaserver`.

## Role: the gate (muscle), not the brain

```
client ──(permalink)──▶ media server ──(kuri)──▶ backend (local | LAN | GCS)
                          │  validates capability        │
                          │  streams / redirects         ▼
                          ▼                          sealed bytes
                    (never re-derives the content ACL)
```

- **Brain = the archivist index** (separate): resolves `<book>/objects/<path>` → kuri, authorizes the
  read against the on-chain listener set, and mints a short-TTL **capability** scoped to the kuri.
- **Muscle = this gateway**: validates the capability, then resolves the kuri to bytes across backends
  (local content store → local-network repo → remote GCS), serving or redirecting.
- Content is **sealed at rest** — the gateway only ever moves ciphertext. The real read boundary is the
  **content key** (granted off-band via keywrap), held by the client. The gateway never sees it.

## Backends

Tried in policy order; the first non-`Miss` wins:

1. **local** — the local content store at `<root>/<scheme>/<ab>/<cd>/<hash>` (the same sharded layout
   the archivist's `LocalDirBackend` writes); served directly.
2. **local network** — a peer content repository on the LAN; fetched/streamed. *(planned)*
3. **GCS** — remote object store; redirect to a signed URL (or proxy). *(planned)*

### Private cloud bucket (the last mile)

A `RemoteBackend` can address a **public/mirror** bucket but can't *sign* a URL for a **private** one —
minting needs the service-account creds, which live with the **index**, not this thin gateway. So a
private bucket is served by relay:

1. Client calls the index `POST /authorize` → `{kuri, capability, redirect_url}`. For a private backend
   the index mints a per-object **signed URL** as `redirect_url` (else it's `null`).
2. Client hits the permalink `GET /<bookUUID>/objects/<path>` with **both** headers:
   `x-mnem-capability: <capability>` and `x-mnem-redirect: <redirect_url>`.
3. The gateway verifies the capability **offline** (same gate as always — for *this* book, unexpired),
   resolves the kuri across the local chain, and **on a miss** 302s to the relayed signed URL.

The capability gate runs first and unchanged, so the redirect is no more privileged than the read the
client was already authorized for. **Local-first still holds**: a held local/LAN copy is served (200);
the relay fires only on a true miss. Only absolute `https` targets are honored (the gate can't be
coerced into `javascript:`/`data:`/`file:`/`http:`), and header values carry no CRLF so there's no
response-splitting surface. The `:8066` permalink + its QR stay the stable address while bytes live in
the private bucket.

## Status

- ✅ **MS-1a** Backend-resolution core: `Kuri`, the `Backend` trait, `Resolution` (serve / redirect /
  miss), `LocalBackend`, and the ordered `Gateway`.
- ✅ **MS-2** Capability gate: `capability::CapabilityVerifier` verifies the index-minted token OFFLINE
  (HMAC-SHA256 over `v1.<payload>`), rejecting expired / wrong-key / tampered / malformed. Verified
  against a GOLDEN token minted by the Python `services/index` `CapabilityMinter` — the cross-language
  interop contract (the test fails if either side's token format drifts).
- ✅ **MS-1b** Axum HTTP surface (`http.rs`): `GET /<bookUUID>/objects/<path>` on `:8066` — the client
  presents the index-minted capability (header `x-mnem-capability`); the server verifies it offline,
  checks it's for this book, then serves the kuri's bytes via the `Gateway` (200) / redirects (302) /
  404s. 401 (missing) and 403 (invalid / expired / wrong-book) otherwise. `main.rs` serves it (env:
  `MS_CAPABILITY_KEY` hex, `MS_STORE_ROOT`, `MS_PORT`).
- ✅ **MS-1c** Private-cloud relay: on a backend miss the server 302s to the index-minted signed URL the
  client relays (`x-mnem-redirect`), gated by the same offline capability check — the private-bucket last
  mile, with local-first preserved and the relay restricted to `https` targets.
- ✅ **Writes take the write verb** (`docs/book-write-capability-plan.md`, W2): `POST /<book>/objects` and
  the bulk `POST /<book>/objects/put` (frames `<kuri> <len>\n<bytes>`, one reference level per request,
  one status line per frame) accept only a WRITE capability (`"v": "w"`, minted by the index's
  `/authorize-write-prefix` behind the actant gate), re-derive every kuri from its bytes, and write
  `create_new` → `sync_all` into `MS_DURABLE_ROOT` (the content bucket mounted read-write, or any
  directory). **Unset, both accept routes refuse (503)**, so a writer keeps its signed PUT rather than get
  `ok` for bytes in a RAM `MS_STORE_ROOT`. `MS_DURABLE_ROOT` must be `MS_STORE_ROOT` or `MS_LAN_ROOT`, or the
  server refuses to start. A stream segment is copied into the store only on a write token.
- ✅ **Ordered bulk accept** (`POST /<book>/objects/put-levels`): a whole commit's reference levels in
  ONE request — `put`'s frames per level, levels separated by a `--\n` barrier line, children first. Same
  capability, durability and limits as `put` (24 MiB, 4096 frames, over the whole request). Level k is
  written only after every frame of level k−1 answered `ok`/`held`; after a level with any other answer,
  every later frame answers `skipped` and is never written, so a failure leaves only complete subtrees.
  A server without the route answers 404/405 and a client falls back to one `put` per level.
- ▢ **MS-3** LAN + GCS backends (the local backend already serves; LAN/GCS are remote-relay enhancements,
  not required for the local e2e eval).

**Functionally complete for the local e2e eval** (gateway + capability + HTTP + local backend + the
private-cloud redirect relay). 118 `cargo test`s green.

## Build

```bash
cargo test
```

## License

mnem-media-server is source-available. It is not open source. Copyright 2026 Portkey Technologies Pte Ltd. It is
offered under the **[PolyForm Noncommercial License 1.0.0](../../LICENSE)** (`PolyForm-Noncommercial-1.0.0` in
`Cargo.toml`), the same licence as the rest of this download, for noncommercial purposes. Every copy must carry the
licence terms and the Required Notice in [`NOTICE`](../../NOTICE).

Any use that the licence does not permit, such as commercial use, needs a separate commercial licence from Portkey
Technologies Pte Ltd. To ask for one, write to info@mnem.com. This section is a summary; the licence text governs.
