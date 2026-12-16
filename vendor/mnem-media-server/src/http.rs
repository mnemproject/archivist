//! The HTTP serving surface (MS-1b): the stable permalink `GET /<bookUUID>/objects/<path>` on `:8066`.
//!
//! The client presents the index-minted **capability** (header `x-mnem-capability`). The media server
//! VERIFIES it offline, checks it's for THIS book, then serves the authorized kuri's bytes via the
//! `Gateway` (local / LAN) or 302-redirects (GCS) — never re-deriving the ACL, never calling the index
//! per request. The bytes are sealed; decryption is the client's. The capability carries the kuri (the
//! index resolved path→kuri at mint time), so the path segment is the stable address, not a second
//! resolution the gateway performs.
//!
//! **Private-GCS last mile.** A `RemoteBackend` can address a public/mirror bucket but can't SIGN a URL
//! for a *private* bucket (minting needs the service-account creds, which live with the index — see
//! `lib.rs`). So for a private bucket the client relays the index-minted, per-object **signed URL** —
//! the `redirect_url` the index returns alongside the capability — in the `x-mnem-redirect` header. When
//! the local backend chain MISSES (the gateway holds no copy), the server 302s to that signed URL. The
//! capability gate runs FIRST and unchanged, so the redirect is no more privileged than the read the
//! client was already authorized for, and the `:8066` permalink + its QR stay the stable address while
//! the bytes live in the private bucket. The relay is honored only after the gate and only for `https`
//! targets (header values can't carry CRLF, so there's no response-splitting surface).

use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use axum::{
    body::Bytes,
    extract::{Path, RawQuery, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post, put},
    Router,
};

use crate::capability::CapabilityVerifier;
use crate::stream::{is_safe_rel, meta_for, StreamMirror, ViewerTracker, VIEWER_WINDOW};
use crate::{content_address, Gateway, Kuri, LocalBackend, Resolution, SizeHint};

const CAPABILITY_HEADER: &str = "x-mnem-capability";
/// Which object a BOOK-SCOPED capability is being used to read. Ignored for a per-object capability,
/// which names its own kuri — so this header can never widen an existing token.
const KURI_HEADER: &str = "x-mnem-kuri";
/// The index-minted, per-object SIGNED URL for a private cloud bucket, relayed by the client (it got it
/// from the index's `/authorize` response, next to the capability). See the module doc.
const REDIRECT_HEADER: &str = "x-mnem-redirect";

/// The most kuris one batch may ask for. Bounds the work a single request can buy: the route is reachable
/// by anyone holding a book-scoped capability, and an unbounded list is an unbounded read.
const MAX_BATCH_KURIS: usize = 4096;

/// The most bytes one batch response may hold. THE bound that actually matters: a count cap alone bounds
/// nothing, because 4096 objects can be a handful of kilobytes or several gigabytes, and this handler
/// assembles its response in memory before sending it. A per-request allocation an unprivileged-ish caller
/// chooses the size of is how one clone takes down the gateway for everyone.
///
/// Hitting it is NOT an error: the response simply stops early and the caller — which already handles a
/// short batch, because misses make batches short anyway — asks for the remainder. Being cut off is
/// indistinguishable from a gateway that held fewer objects, which is a shape the client must handle
/// regardless.
const MAX_BATCH_BYTES: usize = 64 * 1024 * 1024;

/// How many of a batch's objects are stat'd / read CONCURRENTLY, per phase, per request.
///
/// Not a correctness bound — every requested kuri is answered whatever this is — but a fairness one.
/// The work runs on tokio's blocking pool, which is shared by every request the process is serving and
/// is itself capped. Spawning a whole 4096-kuri batch at once would let one clone occupy the pool and
/// stall unrelated reads; capping the fan-out per request means N concurrent clones each get a share.
/// 64-way is still ~64x the serial loop this replaced, which is the part that mattered.
const BATCH_FANOUT: usize = 64;

/// The most bytes one `POST /:book/objects/put` may carry. Under Cloud Run's request ceiling (32 MiB on
/// HTTP/1), and the request is held in memory while it is verified, so it is bounded like a batch read.
/// A client splits a level into requests under this.
pub const MAX_PUT_BYTES: usize = 24 * 1024 * 1024;

/// Why an accept route refuses on a node whose store is not durable (`AppState::durable`).
const NOT_DURABLE: &str = "this node has no durable store (MS_DURABLE_ROOT unset) — write through the signed PUT";

/// The most objects one put request may carry.
const MAX_PUT_FRAMES: usize = 4096;

/// The index-supplied redirect target, accepted only if it's an absolute `https` URL. The index mints
/// `https` cloud signed URLs; constraining the scheme keeps this cap-gated relay from being coerced into
/// a non-`https` scheme (`javascript:`, `data:`, `file:`, a LAN `http:` host). Returns `None` when the
/// header is absent, non-UTF-8, or not `https://…` — the caller then 404s as before.
fn index_supplied_redirect(headers: &HeaderMap) -> Option<String> {
    let url = headers.get(REDIRECT_HEADER)?.to_str().ok()?;
    url.starts_with("https://").then(|| url.to_string())
}

/// Wall-clock unix seconds — the production capability clock.
pub fn now_unix() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0)
}

/// Parse the `/viewers` query string — `c=<client-nonce>&hb=1`. Returns `(client, heartbeat?)`. The nonce
/// is page-generated alphanumeric, so no percent-decoding is needed. Dependency-free.
fn parse_viewer_query(q: Option<&str>) -> (String, bool) {
    let (mut c, mut hb) = (String::new(), false);
    if let Some(q) = q {
        for pair in q.split('&') {
            let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
            match k {
                "c" => c = v.to_string(),
                "hb" => hb = matches!(v, "1" | "true" | "yes"),
                _ => {}
            }
        }
    }
    (c, hb)
}

pub struct AppState {
    pub gateway: Gateway,
    pub verifier: CapabilityVerifier,
    pub now: fn() -> i64,
    /// The local store the push-accept route writes to. `None` → this node doesn't accept pushes (read-only).
    pub store: Option<LocalBackend>,
    /// The PUBLIC stream mirror (PLAT-2): playlists/segments/`live.json`. `None` → this node does not
    /// serve live streaming (the stream routes 404/503).
    pub mirror: Option<Box<dyn StreamMirror>>,
    /// The concurrent-viewer gauge — poll-as-heartbeat on `/:book/stream/<sid>/viewers` (see `ViewerTracker`).
    /// Always present (a plain in-memory counter); harmless on a node that serves no streams.
    pub viewers: ViewerTracker,
    /// The store the accept routes write is DURABLE (`MS_DURABLE_ROOT` is set). Without it they refuse
    /// with 503 — so a writer falls back to its signed PUT into the bucket — rather than answer `ok` for
    /// bytes that live in `/tmp` until the instance recycles (the #737 gate). A laptop sets
    /// `MS_DURABLE_ROOT` to its store directory. The stream copy does not need it: it is best-effort.
    pub durable: bool,
}

pub fn build_router(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/:book_uuid/objects/*path", get(serve))
        .route("/:book_uuid/objects", post(accept))
        // BULK FETCH — many objects, ONE request. The clone path: round trips stop scaling with object
        // count. Registered BEFORE the `*path` GET has a chance to shadow it (different method anyway).
        .route("/:book_uuid/objects/batch", post(batch))
        // BULK ACCEPT — a commit's folders written as ONE request per reference level, on a book WRITE
        // capability. It reads its own body, AFTER the capability check, under its own limit.
        .route("/:book_uuid/objects/put", post(put_batch))
        // ORDERED BULK ACCEPT — every level of a commit in ONE request, level k written only after level
        // k−1 fully landed; after a failure the rest answer `skipped`, unwritten.
        .route("/:book_uuid/objects/put-levels", post(put_levels))
        // PLAT-2 live streaming: the streamer PUTs (cap-gated), anyone GETs (public — a live stream is
        // public by declaration). `*path` is the book-relative object (`<sid>/seg-00001.ts`,
        // `<sid>/live.m3u8`, `live.json`).
        .route("/:book_uuid/stream/*path", put(stream_put).get(stream_get))
        .with_state(state)
}

/// Push-accept (W1 over HTTP): a writer POSTs sealed content bytes; the gateway stores them under the
/// **kuri it derives from the bytes** and returns that kuri. The gate is a valid capability for THIS book
/// — content-addressing makes the write self-validating (a push can only ever store the exact bytes the
/// derived kuri names; it can't forge content under another kuri), so the cap just authorizes *who* may
/// push to the book. The bytes are sealed; the server only ever stores ciphertext.
async fn accept(
    State(state): State<Arc<AppState>>,
    Path(book_uuid): Path<String>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let token = match headers.get(CAPABILITY_HEADER).and_then(|h| h.to_str().ok()) {
        Some(t) => t,
        None => return (StatusCode::UNAUTHORIZED, "missing capability").into_response(),
    };
    let cap = match state.verifier.verify(token, (state.now)()) {
        Some(c) => c,
        None => return (StatusCode::FORBIDDEN, "invalid capability").into_response(),
    };
    if cap.book_uuid != book_uuid {
        return (StatusCode::FORBIDDEN, "capability is for another book").into_response();
    }
    // A WRITE grant only. A read token — a listener's included — used to be enough to push here.
    if !cap.allows_write() {
        return (StatusCode::FORBIDDEN, "capability does not allow writing").into_response();
    }
    let store = match &state.store {
        Some(s) if state.durable => s,
        Some(_) => return (StatusCode::SERVICE_UNAVAILABLE, NOT_DURABLE).into_response(),
        None => return (StatusCode::SERVICE_UNAVAILABLE, "this node does not accept pushes").into_response(),
    };
    let kuri_str = content_address(&body);
    if !cap.covers(&kuri_str) {
        return (StatusCode::FORBIDDEN, "capability does not cover this object").into_response();
    }
    let kuri = match Kuri::parse(&kuri_str) {
        Ok(k) => k,
        Err(_) => return (StatusCode::INTERNAL_SERVER_ERROR, "derived kuri malformed").into_response(),
    };
    let _ = store;
    // OFF THE ASYNC RUNTIME: a durable write is a stripe wait plus an fsync that, on gcsfuse, uploads the
    // object — on one worker that would stall every other request.
    let st = Arc::clone(&state);
    let (book, k, bytes) = (book_uuid.clone(), kuri.clone(), body.clone());
    let stored = tokio::task::spawn_blocking(move || match st.store.as_ref() {
        Some(store) => store.store(&book, &k, &bytes),
        None => Err(std::io::Error::other("no store")),
    })
    .await;
    match stored {
        Ok(Ok(_newly)) => (
            StatusCode::OK,
            [(header::CONTENT_TYPE, "text/plain")],
            kuri_str,
        )
            .into_response(),
        Ok(Err(e)) => {
            eprintln!("mnem-media-server: accept {book_uuid} {kuri_str}: store failed: {e}");
            (StatusCode::INTERNAL_SERVER_ERROR, "store failed").into_response()
        }
        Err(_) => (StatusCode::INTERNAL_SERVER_ERROR, "store failed").into_response(),
    }
}

/// BULK ACCEPT: many objects, ONE request, on a book WRITE capability — the write twin of `batch`.
///
/// The body is frames, `<kuri> <len>\n<len bytes>`, repeated. Every frame's bytes are content-addressed
/// HERE and refused if they hash to anything but the kuri the frame names — the same self-validating write
/// `accept` does, so a holder can only ever put an object at its own address. The response is one line per
/// frame, in order: `<kuri> ok` (newly stored), `<kuri> held` (already present), `<kuri> mismatch`,
/// `<kuri> failed`. A malformed body is refused whole (400) and nothing in it is stored.
///
/// The caller sends ONE REFERENCE LEVEL per request — objects that name each other go in separate
/// requests, children first — so a failure can only ever leave complete subtrees stored. Within a
/// request the frames are written concurrently, like a batch read's stats. To send several levels in
/// one request, use `put_levels`, which keeps their order.
async fn put_batch(
    State(state): State<Arc<AppState>>,
    Path(book_uuid): Path<String>,
    headers: HeaderMap,
    raw_body: axum::body::Body,
) -> Response {
    let body = match read_put_body(&state, &book_uuid, &headers, raw_body).await {
        Ok(b) => b,
        Err(refused) => return refused,
    };
    let frames = match parse_put_frames(&body, MAX_PUT_FRAMES) {
        Ok(f) => f,
        Err(e) => return e.into_response(),
    };
    let lines = write_frames(&state, &book_uuid, &body, &frames).await;
    put_answer(lines)
}

/// The barrier between two levels of a `put-levels` body. A frame header starts with a kuri
/// (`<scheme>://…`), so this line can never be read as one.
const LEVEL_BARRIER: &[u8] = b"--\n";

/// ORDERED BULK ACCEPT: a whole commit's reference levels in ONE request, written in their order.
///
/// Body: the levels, children first, each a non-empty sequence of `put`'s frames, separated by the
/// barrier line `--\n`. Same capability, durability and limits as `put_batch` (the limits apply to the
/// whole request). Level k is written — its frames concurrently, like `put` — only after EVERY frame of
/// level k−1 answered `ok` or `held`. Once a level holds a frame that did not (`mismatch`, `failed`), that
/// level is finished and every frame of every LATER level answers `skipped` and is never written: an
/// object is only ever stored once everything it names below it is, so a failure leaves complete
/// subtrees (#724: a present folder means a complete subtree). The response is one line per frame, in
/// body order, `<kuri> <status>`.
///
/// Why a new route rather than barriers on `put`: an old server would read `put`'s body its own way —
/// unordered — and a client could not tell. A server without THIS route answers 404/405, and the client
/// goes back to one `put` per level.
async fn put_levels(
    State(state): State<Arc<AppState>>,
    Path(book_uuid): Path<String>,
    headers: HeaderMap,
    raw_body: axum::body::Body,
) -> Response {
    let body = match read_put_body(&state, &book_uuid, &headers, raw_body).await {
        Ok(b) => b,
        Err(refused) => return refused,
    };
    let levels = match parse_put_levels(&body, MAX_PUT_FRAMES) {
        Ok(l) => l,
        Err(e) => return e.into_response(),
    };
    let mut lines: Vec<String> = Vec::new();
    let mut failed = false;
    for level in &levels {
        if failed {
            lines.extend(level.iter().map(|(named, _)| format!("{named} skipped")));
            continue;
        }
        let answered = write_frames(&state, &book_uuid, &body, level).await;
        failed = answered.iter().any(|line| !(line.ends_with(" ok") || line.ends_with(" held")));
        lines.extend(answered);
    }
    put_answer(lines)
}

/// The accept routes' shared prelude: a book WRITE capability for THIS book, a durable store, then the
/// body — read ONLY NOW, having authorized the caller (so no one without a book write grant can make this
/// server buffer a large body), and never past `MAX_PUT_BYTES`, enforced while it streams in.
async fn read_put_body(
    state: &AppState,
    book_uuid: &str,
    headers: &HeaderMap,
    raw_body: axum::body::Body,
) -> Result<Bytes, Response> {
    let token = match headers.get(CAPABILITY_HEADER).and_then(|h| h.to_str().ok()) {
        Some(t) => t,
        None => return Err((StatusCode::UNAUTHORIZED, "missing capability").into_response()),
    };
    let cap = match state.verifier.verify(token, (state.now)()) {
        Some(c) => c,
        None => return Err((StatusCode::FORBIDDEN, "invalid capability").into_response()),
    };
    if cap.book_uuid != book_uuid {
        return Err((StatusCode::FORBIDDEN, "capability is for another book").into_response());
    }
    if !cap.allows_write() || !cap.book_scoped() {
        return Err((StatusCode::FORBIDDEN, "a bulk write needs a book write capability").into_response());
    }
    if state.store.is_none() {
        return Err((StatusCode::SERVICE_UNAVAILABLE, "this node does not accept pushes").into_response());
    }
    if !state.durable {
        return Err((StatusCode::SERVICE_UNAVAILABLE, NOT_DURABLE).into_response());
    }
    axum::body::to_bytes(raw_body, MAX_PUT_BYTES)
        .await
        .map_err(|_| (StatusCode::PAYLOAD_TOO_LARGE, "split the level into smaller requests").into_response())
}

/// Write `frames` (slices of `body`) concurrently, `BATCH_FANOUT` at a time, and answer one status line
/// per frame, in order. A frame that fails does not stop the others.
async fn write_frames(
    state: &Arc<AppState>,
    book_uuid: &str,
    body: &Bytes,
    frames: &[(String, std::ops::Range<usize>)],
) -> Vec<String> {
    let mut lines: Vec<String> = Vec::with_capacity(frames.len());
    for chunk in frames.chunks(BATCH_FANOUT) {
        let mut jobs = Vec::with_capacity(chunk.len());
        for (named, range) in chunk {
            let st = Arc::clone(state);
            let book = book_uuid.to_string();
            let named = named.clone();
            let bytes = body.slice(range.clone());
            jobs.push(tokio::task::spawn_blocking(move || store_frame(&st, &book, &named, &bytes)));
        }
        for (job, (named, _)) in jobs.into_iter().zip(chunk) {
            lines.push(job.await.unwrap_or_else(|_| format!("{named} failed")));
        }
    }
    lines
}

/// One frame's write, on the blocking pool: re-derive the kuri from the bytes, then `create_new` →
/// `sync_all` into the store. Answers `<kuri> ok|held|mismatch|failed`.
fn store_frame(state: &AppState, book: &str, named: &str, bytes: &[u8]) -> String {
    let derived = content_address(bytes);
    if derived != named {
        return format!("{named} mismatch");
    }
    let (Ok(kuri), Some(store)) = (Kuri::parse(&derived), state.store.as_ref()) else {
        return format!("{named} failed");
    };
    match store.store(book, &kuri, bytes) {
        Ok(true) => format!("{named} ok"),
        Ok(false) => format!("{named} held"),
        Err(e) => {
            eprintln!("mnem-media-server: put {book} {named}: store failed: {e}");
            format!("{named} failed")
        }
    }
}

fn put_answer(lines: Vec<String>) -> Response {
    let mut out = lines.join("\n");
    out.push('\n');
    (StatusCode::OK, [(header::CONTENT_TYPE, "text/plain")], out).into_response()
}

enum PutBodyError {
    Malformed,
    TooMany,
}

impl IntoResponse for PutBodyError {
    fn into_response(self) -> Response {
        match self {
            PutBodyError::TooMany => (StatusCode::PAYLOAD_TOO_LARGE, "too many objects in one request").into_response(),
            PutBodyError::Malformed => (StatusCode::BAD_REQUEST, "malformed put body").into_response(),
        }
    }
}

type Frame = (String, std::ops::Range<usize>);

/// `(named kuri, byte range)` per frame. `Malformed` unless the body is exactly a non-empty sequence of
/// frames; `TooMany` as soon as it holds more than `max` (counted while parsing, not after).
fn parse_put_frames(body: &[u8], max: usize) -> Result<Vec<Frame>, PutBodyError> {
    let mut levels = parse_frame_runs(body, max, false)?;
    Ok(levels.pop().unwrap_or_default())
}

/// A `put-levels` body: the levels in order, each a non-empty run of frames, separated by
/// `LEVEL_BARRIER`. `Malformed` for an empty body, an empty level, a leading or trailing barrier, or any
/// malformed frame; `TooMany` past `max` frames in the whole request.
fn parse_put_levels(body: &[u8], max: usize) -> Result<Vec<Vec<Frame>>, PutBodyError> {
    parse_frame_runs(body, max, true)
}

/// The one frame parser. With `barriers`, `LEVEL_BARRIER` at a frame boundary ends a level; without, the
/// body is one run (a `--` line is then just a malformed header).
fn parse_frame_runs(body: &[u8], max: usize, barriers: bool) -> Result<Vec<Vec<Frame>>, PutBodyError> {
    use PutBodyError::*;
    if body.is_empty() {
        return Err(Malformed);
    }
    let mut levels: Vec<Vec<Frame>> = Vec::new();
    let mut level: Vec<Frame> = Vec::new();
    let mut count = 0usize;
    let mut i = 0;
    while i < body.len() {
        if barriers && body[i..].starts_with(LEVEL_BARRIER) {
            if level.is_empty() {
                return Err(Malformed);                    // a leading barrier, or two in a row
            }
            levels.push(std::mem::take(&mut level));
            i += LEVEL_BARRIER.len();
            continue;
        }
        if count == max {
            return Err(TooMany);
        }
        let nl = i + body[i..].iter().position(|&b| b == b'\n').ok_or(Malformed)?;
        let head = std::str::from_utf8(&body[i..nl]).map_err(|_| Malformed)?;
        let (kuri, len) = head.rsplit_once(' ').ok_or(Malformed)?;
        if len.is_empty() || !len.bytes().all(|b| b.is_ascii_digit()) {
            return Err(Malformed);                        // digits only: no sign, no space
        }
        let len: usize = len.parse().map_err(|_| Malformed)?;
        Kuri::parse(kuri).map_err(|_| Malformed)?;        // a name that is not a content address: refuse
        let start = nl + 1;
        let end = start.checked_add(len).ok_or(Malformed)?;
        if end > body.len() {
            return Err(Malformed);                        // truncated
        }
        level.push((kuri.to_string(), start..end));
        count += 1;
        i = end;
    }
    if level.is_empty() {
        return Err(Malformed);                            // a trailing barrier
    }
    levels.push(level);
    Ok(levels)
}

/// BULK FETCH (the clone path): many objects in ONE request, so a transfer's round trips scale with the
/// tree's DEPTH rather than its object count.
///
/// WHY THIS SHAPE, and not a server-side "pack" that walks the closure itself. Walking means parsing
/// folder yObjs and following `source.ypath` — the tree semantics that live in `content.navigate`, in
/// Python. A second implementation here would be two definitions of what a book contains, in two
/// languages, and the drift would not look like an error: it would look like a clone that quietly missed
/// objects. So the CALLER names the kuris and this server stays dumb. The client walks level by level and
/// asks for a whole level at a time, which is where the round trips actually go.
///
/// REQUIRES A BOOK-SCOPED CAPABILITY. A per-object token authorizes exactly one kuri and so cannot cover
/// a list; this is the request shape that primitive was minted for.
///
/// Wire format, framed so the client can verify and write as it reads rather than buffering a whole book:
///
/// ```text
///   <kuri> <len>\n<len bytes>      — present
///   <kuri> -1\n                    — this gateway does not hold it (the caller falls back per object)
///   <kuri> -2\n                    — held, but DEFERRED: it did not fit the byte budget. Ask again.
/// ```
///
/// EVERY REQUESTED KURI GETS A FRAME, and the three answers are distinguishable. An earlier version just
/// stopped emitting when the budget ran out, which made "cut off" look exactly like "this gateway holds
/// fewer objects" — and those demand OPPOSITE actions from the caller: fall back per object, versus ask
/// this same route again. It also left recovery resting on an unwritten contract that the frames are an
/// ordered prefix of the request, so a client that re-asked in any other order would never fetch the
/// missing object at all. `-2` removes the contract: the caller re-asks exactly the kuris marked `-2`.
///
/// Every object is content-addressed, so the client re-hashes each frame against the kuri that named it.
/// A truncated or tampered stream is caught per object rather than trusted wholesale, and because each
/// object is written as it verifies, an interrupted transfer leaves a WARM store — the retry asks for a
/// smaller set. Resume costs nothing extra.
async fn batch(
    State(state): State<Arc<AppState>>,
    Path(book_uuid): Path<String>,
    headers: HeaderMap,
    body: String,
) -> Response {
    let token = match headers.get(CAPABILITY_HEADER).and_then(|h| h.to_str().ok()) {
        Some(t) => t,
        None => return (StatusCode::UNAUTHORIZED, "missing capability").into_response(),
    };
    let cap = match state.verifier.verify(token, (state.now)()) {
        Some(c) => c,
        None => return (StatusCode::FORBIDDEN, "invalid capability").into_response(),
    };
    if cap.book_uuid != book_uuid {
        return (StatusCode::FORBIDDEN, "capability is for another book").into_response();
    }
    if !cap.book_scoped() {
        // Refused rather than served one-object-at-a-time: a per-object token names ONE kuri, so honouring
        // it here would mean either ignoring the list (surprising) or serving objects it does not
        // authorize (a hole). The caller already has `GET /objects` for that token.
        return (StatusCode::FORBIDDEN, "batch requires a book-scoped capability").into_response();
    }

    let mut kuris: Vec<Kuri> = Vec::new();
    for line in body.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        if kuris.len() >= MAX_BATCH_KURIS {
            return (StatusCode::BAD_REQUEST, "too many kuris in one batch").into_response();
        }
        match Kuri::parse(line) {
            Ok(k) => kuris.push(k),
            // The same constrained parse the serve route relies on — the caller's list is untrusted input
            // and reaches a path join exactly as the header does.
            Err(_) => return (StatusCode::BAD_REQUEST, "not a content address").into_response(),
        }
    }
    if kuris.is_empty() {
        return (StatusCode::BAD_REQUEST, "no kuris requested").into_response();
    }

    // ---- The four phases. -----------------------------------------------------------------------
    //
    // This route used to be one serial loop of `gateway.resolve`, which had two costs that are easy to
    // conflate and are actually independent:
    //
    //   1. Every object was read one after another, so a folder of N objects cost N sequential store
    //      reads. Removing the per-object ROUND TRIP (the point of this route) did not remove the
    //      per-object WAIT; it moved it from the client to inside this handler. Measured against the
    //      deployed gcsfuse mount, warm: 15.5 ms an object, batched or not.
    //   2. Those reads ran on the async runtime's thread. `Backend::resolve` is blocking file I/O, so
    //      each one parked a tokio worker for the duration — one clone could stall unrelated requests.
    //
    // Both are fixed by the same restructuring, and the ORDER of the phases is what makes it safe:
    // learn every length first (cheap, concurrent), decide the budget reading NOTHING, then read only
    // what the budget accepted. Deciding after reading is what bought the 32GB-for-56MB regression this
    // route already carries a comment about; deciding before reading makes that shape impossible rather
    // than merely bounded.
    let n = kuris.len();

    // Phase 1 — every LENGTH, concurrently, off the runtime. A stat, not a read.
    let mut hints: Vec<SizeHint> = Vec::with_capacity(n);
    for chunk in kuris.chunks(BATCH_FANOUT) {
        let mut jobs = Vec::with_capacity(chunk.len());
        for kuri in chunk {
            let st = Arc::clone(&state);
            let book = book_uuid.clone();
            let k = kuri.clone();
            jobs.push(tokio::task::spawn_blocking(move || st.gateway.size(&book, &k)));
        }
        for j in jobs {
            // A panicked or cancelled stat degrades to `Unknown`, never to `Miss`: `Unknown` costs a
            // read, `Miss` would report a held object absent.
            hints.push(j.await.unwrap_or(SizeHint::Unknown));
        }
    }

    // Phase 2 — decide, in request order, having read nothing.
    #[derive(Clone, Copy, PartialEq)]
    enum Slot {
        /// A known length that fits: read it.
        Read,
        /// No length available (a redirect backend, or one that has not implemented `size`): resolve it
        /// to find out — SERIALLY, in phase 4, under the same running budget the old handler used.
        ///
        /// It is deliberately NOT part of phase 3's concurrent read. Reading unknown-length objects
        /// concurrently means committing to hold all of them before knowing how big any of them is,
        /// which is how a bounded response buys unbounded work — the exact 4096-reads-for-56MB shape
        /// the `-2` deferral exists to prevent, reintroduced through the back door for any backend
        /// that had not opted in. Its own test caught this: the counting double in
        /// `batch_bounds_the_backend_work_not_only_the_response` implements no `size`, so it read all
        /// 256 objects to serve 8.
        ///
        /// So implementing `Backend::size` is what buys the concurrency, and a backend that has not
        /// gets precisely the behaviour it had before this route was parallelized — one wasted read at
        /// the budget edge, and nothing read behind it.
        Probe,
        /// Nothing holds it — `-1`, with no read.
        Absent,
        /// Past the response budget — `-2`, with no read. THE point of the phase split.
        Deferred,
    }
    let mut plan = vec![Slot::Deferred; n];
    let mut budget: usize = 0;
    let mut accepted_any = false;
    for (i, hint) in hints.iter().enumerate() {
        match *hint {
            SizeHint::Known(len) => {
                let len = len as usize;
                // `accepted_any`, not `budget > 0`: an object larger than the whole budget has to be
                // servable from SOME request or it is unreachable through this route forever, so it is
                // accepted when it is the first thing accepted. Everything after it defers.
                if accepted_any && budget.saturating_add(len) > MAX_BATCH_BYTES {
                    break; // this slot and every later one stay `Deferred` — nothing more is read
                }
                budget = budget.saturating_add(len);
                accepted_any = true;
                plan[i] = Slot::Read;
            }
            SizeHint::Unknown => plan[i] = Slot::Probe,
            SizeHint::Miss => plan[i] = Slot::Absent,
        }
    }

    // Phase 3 — read the accepted set, concurrently. In-flight bytes are bounded by the budget the
    // previous phase already agreed to, which is why this fan-out is safe to take: every length here is
    // known and their total is <= MAX_BATCH_BYTES before the first read is issued.
    let mut got: Vec<Option<Resolution>> = vec![None; n];
    let want: Vec<usize> = (0..n).filter(|&i| plan[i] == Slot::Read).collect();
    for chunk in want.chunks(BATCH_FANOUT) {
        let mut jobs = Vec::with_capacity(chunk.len());
        for &i in chunk {
            let st = Arc::clone(&state);
            let book = book_uuid.clone();
            let k = kuris[i].clone();
            jobs.push((i, tokio::task::spawn_blocking(move || st.gateway.resolve(&book, &k))));
        }
        for (i, j) in jobs {
            got[i] = j.await.ok();
        }
    }

    // Phase 4 — frame in request order.
    let mut out: Vec<u8> = Vec::new();
    let mut served: usize = 0;
    let mut served_any = false;
    // Once an unknown-length object has been turned away for size, every later one is marked without
    // being read — the old handler's `deferring` flag, kept for exactly the path that still needs it.
    let mut probe_deferring = false;
    for (i, kuri) in kuris.iter().enumerate() {
        let full = format!("{}://{}", kuri.scheme, kuri.hash);
        if plan[i] == Slot::Probe {
            if probe_deferring {
                out.extend_from_slice(format!("{full} -2\n").as_bytes());
                continue;
            }
            // `spawn_blocking` even though this is serial: it is still blocking file I/O, and parking a
            // tokio worker on it is what let one clone stall unrelated requests.
            let st = Arc::clone(&state);
            let book = book_uuid.clone();
            let k = kuri.clone();
            let res = tokio::task::spawn_blocking(move || st.gateway.resolve(&book, &k)).await.ok();
            match res {
                Some(Resolution::Serve(bytes)) => {
                    if served_any && served + bytes.len() > MAX_BATCH_BYTES {
                        // This one is already read — one wasted read, the bounded price of learning a
                        // length from a backend that cannot state it. Every unknown after it is marked
                        // without being read.
                        out.extend_from_slice(format!("{full} -2\n").as_bytes());
                        probe_deferring = true;
                    } else {
                        out.extend_from_slice(format!("{full} {}\n", bytes.len()).as_bytes());
                        out.extend_from_slice(&bytes);
                        served += bytes.len();
                        served_any = true;
                    }
                }
                _ => out.extend_from_slice(format!("{full} -1\n").as_bytes()),
            }
            continue;
        }
        match (plan[i], got[i].take()) {
            (Slot::Deferred, _) => out.extend_from_slice(format!("{full} -2\n").as_bytes()),
            (Slot::Absent, _) => out.extend_from_slice(format!("{full} -1\n").as_bytes()),
            (_, Some(Resolution::Serve(bytes))) => {
                // DEFER, never truncate. A frame is a header and its exact byte count, so emitting a
                // header that promises N bytes and then fewer would hand the client a corrupt frame —
                // far worse than a short batch. The object goes whole or it is marked `-2`.
                //
                // Re-checked against what is ACTUALLY in the response rather than trusted from phase 2,
                // because phase 2's number came from a stat and this one is the bytes. They agree for a
                // content-addressed store; if they ever disagree, the frame must still be truthful.
                if served_any && served + bytes.len() > MAX_BATCH_BYTES {
                    out.extend_from_slice(format!("{full} -2\n").as_bytes());
                } else {
                    out.extend_from_slice(format!("{full} {}\n", bytes.len()).as_bytes());
                    out.extend_from_slice(&bytes);
                    served += bytes.len();
                    served_any = true;
                }
            }
            // A REDIRECT is not inlined. This gateway would have to fetch the bytes itself to do that,
            // and the whole point of a redirect is that it does not hold them — so it is reported as a
            // miss and the caller takes its ordinary per-object path, which already knows how to follow
            // one. `None` lands here too: a read that panicked is a miss for this request, and the
            // caller's per-object path re-reads it.
            (_, Some(Resolution::Redirect(_))) | (_, Some(Resolution::Miss)) | (_, None) => {
                out.extend_from_slice(format!("{full} -1\n").as_bytes())
            }
        }
    }
    (StatusCode::OK, [(header::CONTENT_TYPE, "application/vnd.mnem.batch")], Bytes::from(out))
        .into_response()
}


async fn serve(
    State(state): State<Arc<AppState>>,
    Path((book_uuid, _path)): Path<(String, String)>,
    headers: HeaderMap,
) -> Response {
    let token = match headers.get(CAPABILITY_HEADER).and_then(|h| h.to_str().ok()) {
        Some(t) => t,
        None => return (StatusCode::UNAUTHORIZED, "missing capability").into_response(),
    };
    let cap = match state.verifier.verify(token, (state.now)()) {
        Some(c) => c,
        None => return (StatusCode::FORBIDDEN, "invalid capability").into_response(),
    };
    if cap.book_uuid != book_uuid {
        return (StatusCode::FORBIDDEN, "capability is for another book").into_response();
    }
    // WHICH object. A per-object capability names its own kuri and is unchanged. A BOOK-SCOPED one
    // authorizes the whole book, so the caller has to say which object it wants — and the URL cannot
    // carry it unambiguously, because a kuri contains `://` and this route's `*path` would have to
    // survive a client, a proxy and a CDN all normalizing that. The header is exact.
    //
    // Trusting the header is sound precisely BECAUSE the token is book-scoped: it authorizes every kuri
    // in this book already, and the book itself still comes from the capability (checked above), so a
    // caller naming another book's kuri reaches a MISS in this book's namespace rather than that book's
    // bytes. Nothing here confers LIST — the caller must already know the kuri.
    let requested = if cap.book_scoped() {
        match headers.get(KURI_HEADER).and_then(|h| h.to_str().ok()) {
            Some(k) => k.to_string(),
            None => {
                return (StatusCode::BAD_REQUEST, "book-scoped capability needs the x-mnem-kuri header")
                    .into_response()
            }
        }
    } else {
        cap.kuri.clone()
    };
    // Parse — and `Kuri::parse` is where the header is made safe. It admits only `<lowercase>://<hex>`,
    // because both backends interpolate the hash into a location: `PathBuf::join` with an ABSOLUTE
    // component discards everything to its left, and `../` traverses a URL. Unconstrained, this header
    // was an arbitrary file read AND a way into another book's namespace — see `Kuri::parse`.
    //
    // WHOSE FAULT decides the status. A bad value in the HEADER is the caller's error (400); a bad value
    // inside a verified capability is the index's (500), and that one really is an alarm. Answering 500
    // for both blamed the minter for a string the caller chose, on the surface a 5xx is watched from.
    let kuri = match Kuri::parse(&requested) {
        Ok(k) => k,
        Err(_) if cap.book_scoped() => {
            return (StatusCode::BAD_REQUEST, "x-mnem-kuri is not a content address").into_response()
        }
        Err(_) => return (StatusCode::INTERNAL_SERVER_ERROR, "capability kuri malformed").into_response(),
    };
    // `covers()` is deliberately NOT re-checked here. For a per-object capability `requested` IS
    // `cap.kuri`, and for a book-scoped one `covers()` is true by definition — so the check was
    // unreachable either way, and an unreachable guard reads as protection that is not there. What
    // actually enforces the boundary is above: a per-object capability never reads the header, the book
    // comes from the capability, and `Kuri::parse` constrains the value. `covers()` remains the single
    // definition of the question and is pinned at the unit level.
    match state.gateway.resolve(&book_uuid, &kuri) {
        Resolution::Serve(bytes) => (
            StatusCode::OK,
            [(header::CONTENT_TYPE, "application/octet-stream")],
            Bytes::from(bytes),
        )
            .into_response(),
        Resolution::Redirect(url) => {
            (StatusCode::FOUND, [(header::LOCATION, url)]).into_response()
        }
        // No backend holds the bytes. For a PRIVATE cloud bucket that's expected: the gateway can't sign,
        // so the client relays the index-minted signed URL (gate ② already passed for THIS book). 302 to
        // it — local-first still wins (a held copy is served above; this fires only on a true miss).
        Resolution::Miss => match index_supplied_redirect(&headers) {
            Some(url) => (StatusCode::FOUND, [(header::LOCATION, url)]).into_response(),
            None => (StatusCode::NOT_FOUND, "not held by this gateway").into_response(),
        },
    }
}

/// Live push (PLAT-2): the streamer PUTs a playlist / segment / `live.json` into the book's PUBLIC
/// mirror. Cap-gated for THIS book (same gate as `accept` — it authorizes *who* may write the stream;
/// the read side is public). A `.ts` segment is ALSO content-addressed into the local store when this
/// node accepts pushes (the sovereign copy behind the public mirror) and its blake3 kuri is returned —
/// that kuri is what the `stream_session` yObj records. Non-segment objects return `ok`.
async fn stream_put(
    State(state): State<Arc<AppState>>,
    Path((book_uuid, path)): Path<(String, String)>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let token = match headers.get(CAPABILITY_HEADER).and_then(|h| h.to_str().ok()) {
        Some(t) => t,
        None => return (StatusCode::UNAUTHORIZED, "missing capability").into_response(),
    };
    let cap = match state.verifier.verify(token, (state.now)()) {
        Some(c) => c,
        None => return (StatusCode::FORBIDDEN, "invalid capability").into_response(),
    };
    if cap.book_uuid != book_uuid {
        return (StatusCode::FORBIDDEN, "capability is for another book").into_response();
    }
    if !is_safe_rel(&path) {
        return (StatusCode::BAD_REQUEST, "unsafe stream path").into_response();
    }
    let mirror = match &state.mirror {
        Some(m) => m,
        None => return (StatusCode::SERVICE_UNAVAILABLE, "this node does not serve streaming").into_response(),
    };
    if mirror.put(&book_uuid, &path, &body).is_err() {
        return (StatusCode::INTERNAL_SERVER_ERROR, "mirror write failed").into_response();
    }
    // A segment is immutable content: dual-home it into the sovereign store and report its kuri — ONLY on
    // a WRITE grant. This route still takes a read token for the public mirror (its minters issue read
    // tokens; the book-write plan's W4 moves them), but the store is what the accept routes write, and
    // durable once `MS_DURABLE_ROOT` is set: a read token must not reach it through here.
    if path.ends_with(".ts") || path.ends_with(".m4s") {
        let kuri_str = content_address(&body);
        if let (true, Some(_)) = (cap.allows_write(), &state.store) {
            if let Ok(kuri) = Kuri::parse(&kuri_str) {
                // best-effort sovereign copy, off the async runtime; a failure is logged, never silent
                let st = Arc::clone(&state);
                let (book, bytes, name) = (book_uuid.clone(), body.clone(), kuri_str.clone());
                let copied = tokio::task::spawn_blocking(move || match st.store.as_ref() {
                    Some(store) => store.store(&book, &kuri, &bytes).map(|_| ()),
                    None => Ok(()),
                })
                .await;
                if let Ok(Err(e)) = copied {
                    eprintln!("mnem-media-server: stream {book_uuid} {name}: sovereign copy failed: {e}");
                }
            }
        }
        return (StatusCode::OK, [(header::CONTENT_TYPE, "text/plain")], kuri_str).into_response();
    }
    (StatusCode::OK, [(header::CONTENT_TYPE, "text/plain")], "ok").into_response()
}

/// Live read (PLAT-2): serve a stream object from the PUBLIC mirror — NO capability (a live stream is
/// public by prior declaration, the EP-3 egress act). In production Cloudflare→GCS fronts this and the
/// gateway is only the origin/dev path; the `Cache-Control` per extension (`meta_for`) is what makes
/// fan-out O(1) in viewers. Path-safety is enforced so a read can never escape the book's mirror.
async fn stream_get(
    State(state): State<Arc<AppState>>,
    Path((book_uuid, path)): Path<(String, String)>,
    RawQuery(query): RawQuery,
) -> Response {
    if !is_safe_rel(&path) {
        return (StatusCode::BAD_REQUEST, "unsafe stream path").into_response();
    }
    // Concurrent-viewer gauge: `<sid>/viewers` is NOT a mirror object — it's the poll-as-heartbeat
    // counter endpoint. `hb=1&c=<nonce>` (the watch page) records a beat; no hb (the listing page)
    // just reads. `no-store` so it bypasses the CDN and reaches origin — the only reliable live signal.
    if let Some(sid) = path.strip_suffix("/viewers") {
        if !sid.is_empty() {
            let (c, hb) = parse_viewer_query(query.as_deref());
            let count = if hb && !c.is_empty() {
                state.viewers.heartbeat(&book_uuid, sid, &c, VIEWER_WINDOW)
            } else {
                state.viewers.count(&book_uuid, sid, VIEWER_WINDOW)
            };
            return (
                StatusCode::OK,
                [
                    (header::CONTENT_TYPE, "application/json"),
                    (header::CACHE_CONTROL, "no-store"),
                ],
                format!("{{\"count\":{count}}}"),
            )
                .into_response();
        }
    }
    let mirror = match &state.mirror {
        Some(m) => m,
        None => return (StatusCode::SERVICE_UNAVAILABLE, "this node does not serve streaming").into_response(),
    };
    match mirror.get(&book_uuid, &path) {
        Some(bytes) => {
            let meta = meta_for(&path);
            (
                StatusCode::OK,
                [
                    (header::CONTENT_TYPE, meta.content_type),
                    (header::CACHE_CONTROL, meta.cache_control),
                ],
                Bytes::from(bytes),
            )
                .into_response()
        }
        None => (StatusCode::NOT_FOUND, "no such stream object").into_response(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::stream::LocalDirMirror;
    use crate::Backend;
    use axum::body::Body;
    use axum::http::Request;
    use tempfile::tempdir;
    use tower::ServiceExt; // oneshot

    // The GOLDEN capability (Python-minted: key=[b'0';32], book "BK", kuri blake3://ab*32, exp=1060).
    const GOLDEN: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiJibGFrZTM6Ly9hYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiIn0.UJu55X5Enwrl70tF_uXkLSADupZiL1LVUsdTy1b9qx8";
    const KURI: &str = "blake3://abababababababababababababababababababababababababababababababab";

    fn at_1030() -> i64 {
        1030
    }
    fn at_9999() -> i64 {
        9999
    }

    struct Fixed(Resolution);
    impl Backend for Fixed {
        fn resolve(&self, _book_uuid: &str, _kuri: &Kuri) -> Resolution {
            self.0.clone()
        }
    }

    /// A backend that SERVES THE KURI IT WAS ASKED FOR, so a test can tell WHICH object was resolved.
    ///
    /// `Fixed` returns the same bytes whatever it is handed, which makes it useless for the one question
    /// that matters about the kuri header: a test asserting "the header did not widen this token" passed
    /// identically when the header WAS honoured, because both answers had the same body. A double that
    /// cannot distinguish the bug from the fix certifies the bug.
    struct EchoKuri;
    impl Backend for EchoKuri {
        fn resolve(&self, _book_uuid: &str, kuri: &Kuri) -> Resolution {
            Resolution::Serve(format!("{}://{}", kuri.scheme, kuri.hash).into_bytes())
        }
    }

    fn app_echo(now: fn() -> i64) -> Router {
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(EchoKuri)]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now,
            store: None,
            mirror: None,
            viewers: ViewerTracker::new(),
            durable: true,
        };
        build_router(Arc::new(state))
    }

    fn app(resolution: Resolution, now: fn() -> i64) -> Router {
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(Fixed(resolution))]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now,
            store: None,
            mirror: None,
            viewers: ViewerTracker::new(),
            durable: true,
        };
        build_router(Arc::new(state))
    }

    // a node that ACCEPTS pushes: a real local store + a gateway reading the same root
    fn app_accept(root: &std::path::Path, now: fn() -> i64) -> Router {
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(LocalBackend::new(root))]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now,
            store: Some(LocalBackend::new(root)),
            mirror: None,
            viewers: ViewerTracker::new(),
            durable: true,
        };
        build_router(Arc::new(state))
    }

    // a node that SERVES LIVE STREAMS: a public mirror + a sovereign store (both under `root`)
    fn app_stream(root: &std::path::Path, now: fn() -> i64) -> Router {
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(LocalBackend::new(root))]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now,
            store: Some(LocalBackend::new(root)),
            mirror: Some(Box::new(LocalDirMirror::new(root.join("mirror")))),
            viewers: ViewerTracker::new(),
            durable: true,
        };
        build_router(Arc::new(state))
    }

    fn put_req(uri: &str, cap: Option<&str>, body: Vec<u8>) -> Request<Body> {
        let mut b = Request::builder().method("PUT").uri(uri);
        if let Some(c) = cap {
            b = b.header(CAPABILITY_HEADER, c);
        }
        b.body(Body::from(body)).unwrap()
    }

    fn req(uri: &str, cap: Option<&str>) -> Request<Body> {
        let mut b = Request::builder().uri(uri);
        if let Some(c) = cap {
            b = b.header(CAPABILITY_HEADER, c);
        }
        b.body(Body::empty()).unwrap()
    }

    // like `req`, but also relays an index-minted redirect (the `x-mnem-redirect` header)
    fn req_redirect(uri: &str, cap: Option<&str>, redirect: &str) -> Request<Body> {
        let mut b = Request::builder().uri(uri).header(REDIRECT_HEADER, redirect);
        if let Some(c) = cap {
            b = b.header(CAPABILITY_HEADER, c);
        }
        b.body(Body::empty()).unwrap()
    }

    fn post_req(uri: &str, cap: Option<&str>, body: Vec<u8>) -> Request<Body> {
        let mut b = Request::builder().method("POST").uri(uri);
        if let Some(c) = cap {
            b = b.header(CAPABILITY_HEADER, c);
        }
        b.body(Body::from(body)).unwrap()
    }

    async fn body_of(resp: Response) -> Vec<u8> {
        axum::body::to_bytes(resp.into_body(), usize::MAX).await.unwrap().to_vec()
    }

    // GOLDEN BOOK-SCOPED token (Python `mint_book("BK", ttl=60)` at clock=1000) — same cross-language
    // contract as GOLDEN.
    const GOLDEN_BOOK: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiIqIn0.PTGoCDtsA4YOF5l6HXNwR8fJP_y_OI9i6FYFu3Esq6o";

    // GOLDEN BOOK WRITE token: Python `CapabilityMinter.mint_book("BK", ttl=60, verb=WRITE)` at clock=1000.
    // The accept routes take ONLY this kind; every other token here is a read grant.
    const GOLDEN_WRITE_BOOK: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiIqIiwidiI6IncifQ.C9OiUkijWVewanJI2egBLBVE-qPml7BRivVxhZ58WpI";
    // A PER-OBJECT write token for `blake3://ab…` (the Python minter never issues one; the verifier still
    // must not let it cover other objects).
    const GOLDEN_WRITE_ONE: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiJibGFrZTM6Ly9hYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiIiwidiI6IncifQ.DTVz0URvx3jD92zuCj2SQllSPogpw_7g_KU8hLv-avM";
    const A_KURI: &str = "blake3://abababababababababababababababababababababababababababababababab";

    // like `req`, but names WHICH object a book-scoped capability is being used for
    fn req_kuri(uri: &str, cap: Option<&str>, kuri: Option<&str>) -> Request<Body> {
        let mut b = Request::builder().uri(uri);
        if let Some(c) = cap {
            b = b.header(CAPABILITY_HEADER, c);
        }
        if let Some(k) = kuri {
            b = b.header(KURI_HEADER, k);
        }
        b.body(Body::empty()).unwrap()
    }

    // ---- BULK FETCH: many objects, ONE request ----------------------------------------------------

    fn batch_req(uri: &str, cap: Option<&str>, kuris: &[&str]) -> Request<Body> {
        let mut b = Request::builder().method("POST").uri(uri);
        if let Some(c) = cap {
            b = b.header(CAPABILITY_HEADER, c);
        }
        b.body(Body::from(kuris.join("\n"))).unwrap()
    }

    /// Parse the framed stream back into `(kuri, Option<bytes>)`, the way a client must.
    fn parse_batch(raw: &[u8]) -> Vec<(String, Option<Vec<u8>>)> {
        parse_batch_full(raw).0
    }

    /// …and the negative-status codes alongside, for the tests that care which kind of absence it was.
    fn parse_batch_full(raw: &[u8]) -> (Vec<(String, Option<Vec<u8>>)>, Vec<(String, i64)>) {
        let mut statuses: Vec<(String, i64)> = Vec::new();
        let mut out = Vec::new();
        let mut i = 0usize;
        while i < raw.len() {
            let nl = raw[i..].iter().position(|b| *b == b'\n').expect("frame header must end in \\n") + i;
            let head = String::from_utf8(raw[i..nl].to_vec()).unwrap();
            let (kuri, len) = head.rsplit_once(' ').expect("frame header is `<kuri> <len>`");
            i = nl + 1;
            let len: i64 = len.parse().unwrap();
            if len < 0 {
                // -1 not held, -2 deferred over budget — the test must be able to tell them apart, since
                // they ask the caller to do opposite things.
                statuses.push((kuri.to_string(), len));
                out.push((kuri.to_string(), None));
            } else {
                let end = i + len as usize;
                out.push((kuri.to_string(), Some(raw[i..end].to_vec())));
                i = end;
            }
        }
        (out, statuses)
    }

    #[tokio::test]
    async fn batch_returns_every_requested_object_in_one_request() {
        // The whole point: N objects, one round trip. Served by the ECHOING backend so each frame's bytes
        // are distinguishable — a double that returned the same bytes for every kuri could not tell a
        // correct stream from one that repeated a single object N times.
        let app = app_echo(at_1030);
        let a = "blake3://abab";
        let b = "blake3://cdcd";
        let c = "blake3://0f0f";
        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &[a, b, c]))
            .await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let frames = parse_batch(&body_of(resp).await);
        assert_eq!(frames.len(), 3, "one frame per requested kuri");
        for (want, (kuri, bytes)) in [a, b, c].iter().zip(frames.iter()) {
            assert_eq!(kuri, want);
            assert_eq!(bytes.as_deref(), Some(want.as_bytes()), "frame carried the wrong object");
        }
    }

    #[tokio::test]
    async fn batch_reports_a_miss_per_object_instead_of_failing_the_whole_request() {
        // A gateway that holds nothing must still answer: the caller falls back per object for the misses
        // and keeps whatever it did get. Failing the request would throw away the hits too.
        let app = app(Resolution::Miss, at_1030);
        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &["blake3://abab"]))
            .await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(parse_batch(&body_of(resp).await), vec![("blake3://abab".to_string(), None)]);
    }

    #[tokio::test]
    async fn batch_refuses_a_per_object_capability() {
        // THE authorization property. A per-object token names ONE kuri, so it cannot cover a list;
        // honouring it here would mean serving objects it does not authorize.
        let app = app_echo(at_1030);
        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN), &["blake3://abab"]))
            .await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        // positive control: the SAME request with a book-scoped token is served
        let ok = app_echo(at_1030)
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &["blake3://abab"]))
            .await.unwrap();
        assert_eq!(ok.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn batch_is_bound_to_its_capabilitys_book() {
        let app = app_echo(at_1030);
        let resp = app.oneshot(batch_req("/BK2/objects/batch", Some(GOLDEN_BOOK), &["blake3://abab"]))
            .await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn batch_refuses_a_kuri_that_would_escape_the_store() {
        // The caller's list is untrusted input reaching a path join, exactly as the header is — so it gets
        // the same constrained parse, and one bad entry refuses the request rather than being skipped.
        for bad in ["blake3:///etc/passwd", "blake3://../../BK2/blake3/cd/cd/cdcd0000", "not-a-kuri"] {
            let resp = app_echo(at_1030)
                .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &["blake3://abab", bad]))
                .await.unwrap();
            assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "batch accepted {bad:?}");
        }
    }

    /// A backend whose every object is `size` bytes — so the BYTE budget can be exercised without a
    /// fixture that is itself 64MB.
    struct BigBytes(usize);
    impl Backend for BigBytes {
        fn resolve(&self, _book_uuid: &str, _kuri: &Kuri) -> Resolution {
            Resolution::Serve(vec![b'x'; self.0])
        }
    }

    fn app_big(size: usize, now: fn() -> i64) -> Router {
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(BigBytes(size))]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now,
            store: None,
            mirror: None,
            viewers: ViewerTracker::new(),
            durable: true,
        };
        build_router(Arc::new(state))
    }

    /// A backend that COUNTS its resolves — so "the work is bounded" is measured, not asserted.
    struct CountingBig {
        size: usize,
        reads: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    }
    impl Backend for CountingBig {
        fn resolve(&self, _b: &str, _k: &Kuri) -> Resolution {
            self.reads.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Resolution::Serve(vec![b'x'; self.size])
        }
    }

    /// A backend that STATES ITS LENGTHS — the production shape (`LocalBackend` stats the file) — and
    /// counts stats and reads SEPARATELY.
    ///
    /// Every batch double before this one implemented `resolve` only, so every batch test exercised the
    /// unknown-length FALLBACK and the concurrent, stat-first path had no test at all. That is the
    /// headline behaviour of the change these tests were written for, and it was the untested half.
    /// Its bytes are derived from the kuri so a mis-assembled response is detectable, not merely short.
    struct CountingSized {
        len: usize,
        stats: std::sync::Arc<std::sync::atomic::AtomicUsize>,
        reads: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    }
    impl Backend for CountingSized {
        fn resolve(&self, _b: &str, k: &Kuri) -> Resolution {
            self.reads.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let mut bytes = vec![b'x'; self.len];
            let tag = k.hash.as_bytes();
            bytes[..tag.len().min(self.len)].copy_from_slice(&tag[..tag.len().min(self.len)]);
            Resolution::Serve(bytes)
        }
        fn size(&self, _b: &str, _k: &Kuri) -> SizeHint {
            self.stats.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            SizeHint::Known(self.len as u64)
        }
    }

    /// A backend whose READ blocks for `delay`, with a length it can state for free. The only way to
    /// tell a concurrent resolve from a serial one is to make the resolve take time.
    struct SlowSized {
        len: usize,
        delay: std::time::Duration,
    }
    impl Backend for SlowSized {
        fn resolve(&self, _b: &str, k: &Kuri) -> Resolution {
            std::thread::sleep(self.delay);
            let mut bytes = vec![b'x'; self.len];
            let tag = k.hash.as_bytes();
            bytes[..tag.len().min(self.len)].copy_from_slice(&tag[..tag.len().min(self.len)]);
            Resolution::Serve(bytes)
        }
        fn size(&self, _b: &str, _k: &Kuri) -> SizeHint {
            SizeHint::Known(self.len as u64)
        }
    }

    fn app_backend(b: Box<dyn Backend>) -> Router {
        let state = AppState {
            gateway: Gateway::new(vec![b]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now: at_1030, store: None, mirror: None, viewers: ViewerTracker::new(), durable: true,
        };
        build_router(Arc::new(state))
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn batch_resolves_a_folder_concurrently_not_one_after_another() {
        // THE headline claim, and the one a passing suite did not establish. Removing the per-object
        // ROUND TRIP (what this route is for) did not remove the per-object WAIT: the handler read the
        // objects one after another inside itself, measured at 15.5ms an object against the deployed
        // gcsfuse mount whether batched or not.
        //
        // A timing assertion, because concurrency has no other observable. The margin is deliberately
        // enormous — serial is 16 x 60ms = 960ms and this allows 400ms — so it fails on the behaviour
        // and not on a slow machine. Revert phase 3 to a serial loop and this is the test that goes red.
        let delay = std::time::Duration::from_millis(60);
        let app = app_backend(Box::new(SlowSized { len: 64, delay }));
        let kuris: Vec<String> = (0..16).map(|i| format!("blake3://{i:08x}")).collect();
        let refs: Vec<&str> = kuris.iter().map(|s| s.as_str()).collect();

        let t = std::time::Instant::now();
        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let frames = parse_batch(&body_of(resp).await);
        let elapsed = t.elapsed();

        // it did the work: every object served, and each frame carries ITS OWN kuri's bytes
        assert_eq!(frames.len(), refs.len());
        for (name, body) in &frames {
            let body = body.as_ref().expect("every object serves");
            let hash = name.strip_prefix("blake3://").unwrap();
            assert!(body.starts_with(hash.as_bytes()), "frame {name} carries another object's bytes");
        }
        assert!(elapsed < std::time::Duration::from_millis(400),
                "16 objects x {delay:?} took {elapsed:?} — resolved serially, not concurrently");
    }

    /// `CountingSized` with a MISS for some kuris, so "a miss costs no read" can be asserted. The sized
    /// doubles all served unconditionally, so `SizeHint::Miss` never reached the planner and mutating it
    /// to `Probe` left the whole suite green.
    struct CountingSizedWithMisses {
        len: usize,
        absent: std::collections::HashSet<String>,
        reads: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    }
    impl Backend for CountingSizedWithMisses {
        fn resolve(&self, _b: &str, k: &Kuri) -> Resolution {
            self.reads.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            if self.absent.contains(&k.hash) {
                return Resolution::Miss;
            }
            Resolution::Serve(vec![b'x'; self.len])
        }
        fn size(&self, _b: &str, k: &Kuri) -> SizeHint {
            if self.absent.contains(&k.hash) {
                SizeHint::Miss
            } else {
                SizeHint::Known(self.len as u64)
            }
        }
    }

    #[tokio::test]
    async fn batch_serves_an_object_larger_than_the_whole_budget_ON_THE_SIZED_PATH() {
        // The oversized-object exception had NO test on the path production takes. Two tests guard it —
        // `batch_still_serves_one_object_larger_than_the_whole_budget` and
        // `an_oversized_object_is_reachable_even_behind_a_miss` — and both use doubles with no `size`, so
        // once the stat-first path existed they covered only the FALLBACK. Deleting `accepted_any &&` from
        // the phase-2 budget test left all 93 green while making any object over the budget permanently
        // unreachable through this route for every real backend, which is exactly the state those two
        // tests exist to prevent.
        //
        // An object larger than the entire budget must be servable from SOME request or it can never be
        // fetched at all; accepting it when it is the first thing accepted is what guarantees that request
        // exists.
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc as StdArc;

        let huge = MAX_BATCH_BYTES + 1024;
        let stats = StdArc::new(AtomicUsize::new(0));
        let reads = StdArc::new(AtomicUsize::new(0));
        let app = app_backend(Box::new(CountingSized {
            len: huge, stats: stats.clone(), reads: reads.clone(),
        }));
        let kuris: Vec<String> = (0..3).map(|i| format!("blake3://{i:08x}")).collect();
        let refs: Vec<&str> = kuris.iter().map(|s| s.as_str()).collect();

        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let (frames, statuses) = parse_batch_full(&body_of(resp).await);

        let served: Vec<&String> = frames.iter().filter(|(_, b)| b.is_some()).map(|(k, _)| k).collect();
        assert_eq!(served.len(), 1, "the oversized object is unreachable through this route: {served:?}");
        assert_eq!(served[0], &kuris[0], "the object served must be the FIRST one asked for");
        assert_eq!(statuses.iter().filter(|(_, c)| *c == -2).count(), 2, "the rest must defer, not vanish");
        // …and the two that deferred were never read, which is the other half of the contract
        assert_eq!(reads.load(Ordering::SeqCst), 1, "a deferred oversized object was read");
        assert_eq!(stats.load(Ordering::SeqCst), 3);
    }

    #[tokio::test]
    async fn batch_reports_a_MISS_without_reading_it() {
        // `SizeHint::Miss` means no backend holds the kuri, so there is nothing to read and the answer is
        // `-1`. Mutating `Miss => Slot::Probe` survived the whole suite because no sized double ever
        // returned `Miss` — the planner's cheapest branch was the one nothing exercised.
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc as StdArc;

        let reads = StdArc::new(AtomicUsize::new(0));
        let kuris: Vec<String> = (0..6).map(|i| format!("blake3://{i:08x}")).collect();
        let absent: std::collections::HashSet<String> =
            kuris[3..].iter().map(|k| k.trim_start_matches("blake3://").to_string()).collect();
        let app = app_backend(Box::new(CountingSizedWithMisses {
            len: 32, absent, reads: reads.clone(),
        }));
        let refs: Vec<&str> = kuris.iter().map(|s| s.as_str()).collect();

        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs)).await.unwrap();
        let (frames, statuses) = parse_batch_full(&body_of(resp).await);

        assert_eq!(frames.len(), 6, "every kuri must still be answered");
        assert_eq!(frames.iter().filter(|(_, b)| b.is_some()).count(), 3, "the held ones must be served");
        assert_eq!(statuses.iter().filter(|(_, c)| *c == -1).count(), 3, "the absent ones must be -1");
        assert_eq!(reads.load(Ordering::SeqCst), 3, "a MISS was resolved — a stat already said it is absent");
    }

    #[tokio::test]
    async fn batch_reads_only_what_it_serves_when_the_backend_states_lengths() {
        // The sibling of `batch_bounds_the_backend_work_not_only_the_response`, for the path that has a
        // length to work from. That test allows `served + 1` — one wasted read is the bounded price of
        // discovering a size by reading it. A backend that can STATE its sizes should pay even that once
        // never: the budget is decided from stats, so a deferred object is never read AT ALL.
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc as StdArc;

        let per = 8 * 1024 * 1024;                          // 8MB each → 8 fit in the 64MB budget
        let stats = StdArc::new(AtomicUsize::new(0));
        let reads = StdArc::new(AtomicUsize::new(0));
        let app = app_backend(Box::new(CountingSized {
            len: per, stats: stats.clone(), reads: reads.clone(),
        }));
        let kuris: Vec<String> = (0..256).map(|i| format!("blake3://{i:08x}")).collect();
        let refs: Vec<&str> = kuris.iter().map(|s| s.as_str()).collect();

        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let (frames, statuses) = parse_batch_full(&body_of(resp).await);

        // every kuri answered, as always
        assert_eq!(frames.len(), refs.len());
        let served = frames.iter().filter(|(_, b)| b.is_some()).count();
        let deferred = statuses.iter().filter(|(_, c)| *c == -2).count();
        assert_eq!(served + deferred, refs.len());
        assert!(served > 0, "nothing was served — the rest of this test would be vacuous");

        // EXACTLY what was served, not served-plus-one. This is the assertion that fails if the budget
        // is decided after reading instead of before.
        let r = reads.load(Ordering::SeqCst);
        assert_eq!(r, served, "read {r} objects to serve {served} — a deferred object was read");
        // …and the cheap half did scale with the request, which is what makes the above affordable.
        assert_eq!(stats.load(Ordering::SeqCst), refs.len());
    }

    #[tokio::test]
    async fn batch_serves_the_same_frames_whether_the_backend_states_a_length_or_not() {
        // The two paths must be indistinguishable to a client. A backend that implements `size` takes
        // the concurrent stat-first path; one that does not takes the serial fallback. If those ever
        // disagree about the BYTES, adding `size` to a backend silently changes what callers receive.
        use std::sync::atomic::AtomicUsize;
        use std::sync::Arc as StdArc;

        let kuris: Vec<String> = (0..12).map(|i| format!("blake3://{i:08x}")).collect();
        let refs: Vec<&str> = kuris.iter().map(|s| s.as_str()).collect();
        let sized = app_backend(Box::new(CountingSized {
            len: 40, stats: StdArc::new(AtomicUsize::new(0)), reads: StdArc::new(AtomicUsize::new(0)),
        }));
        // `Unsized` = the same bytes, no `size` — so any difference is the PATH, not the content.
        struct Unsized(usize);
        impl Backend for Unsized {
            fn resolve(&self, _b: &str, k: &Kuri) -> Resolution {
                let mut bytes = vec![b'x'; self.0];
                let tag = k.hash.as_bytes();
                bytes[..tag.len().min(self.0)].copy_from_slice(&tag[..tag.len().min(self.0)]);
                Resolution::Serve(bytes)
            }
        }
        let unsized_app = app_backend(Box::new(Unsized(40)));

        let a = body_of(sized.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs))
            .await.unwrap()).await;
        let b = body_of(unsized_app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs))
            .await.unwrap()).await;
        assert_eq!(parse_batch(&a).len(), refs.len(), "the sized path served nothing to compare");
        assert_eq!(a, b, "the stat-first path and the fallback framed the same objects differently");
    }

    #[tokio::test]
    async fn batch_bounds_the_backend_work_not_only_the_response() {
        // The regression this exists to prevent, and it passed 85 tests. `Backend::resolve` returns owned
        // bytes, so resolving an object in order to defer it reads it off the store IN FULL and discards
        // it. Continuing past the budget — for better packing — cost 4096 reads / 32GB read to emit a 56MB
        // response, from ONE capability-gated request, against a gcsfuse mount.
        //
        // The budget bounds the RESPONSE; `MAX_BATCH_KURIS` bounds the COUNT. Neither bounds the bytes
        // PULLED, which is what this pins: reads must be proportional to what was SERVED, not to what was
        // asked for.
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc as StdArc;

        let per = 8 * 1024 * 1024;                       // 8MB each → 8 fit in the 64MB budget
        let reads = StdArc::new(AtomicUsize::new(0));
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(CountingBig { size: per, reads: reads.clone() })]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now: at_1030, store: None, mirror: None, viewers: ViewerTracker::new(), durable: true,
        };
        let kuris: Vec<String> = (0..256).map(|i| format!("blake3://{i:08x}")).collect();
        let refs: Vec<&str> = kuris.iter().map(|s| s.as_str()).collect();

        let resp = build_router(StdArc::new(state))
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let (frames, statuses) = parse_batch_full(&body_of(resp).await);

        // the contract is unchanged: every kuri still answered
        assert_eq!(frames.len(), refs.len());
        let served = frames.iter().filter(|(_, b)| b.is_some()).count();
        let deferred = statuses.iter().filter(|(_, c)| *c == -2).count();
        assert_eq!(served + deferred, refs.len());

        // …and the WORK is proportional to what was served. One extra read is the bounded price of
        // learning the size of the object that did not fit.
        let n = reads.load(Ordering::SeqCst);
        assert!(n <= served + 1, "resolved {n} objects to serve {served} — deferred objects were read");
        assert!(n < refs.len() / 4, "resolves ({n}) scaled with the REQUEST, not with the response");
    }

    #[tokio::test]
    async fn batch_defers_over_budget_and_answers_every_requested_kuri() {
        // The count cap bounds nothing on its own — 4096 objects can be kilobytes or gigabytes, and this
        // handler assembles its response in memory. A per-request allocation whose size the CALLER picks
        // is how one clone takes the gateway down for everyone.
        //
        // Asserted on the CONTRACT, not just the size: every requested kuri comes back with a frame, and a
        // deferral is marked `-2` so the caller can tell it from `-1` (not held). Those demand opposite
        // actions — ask this route again, versus fall back per object — so a response that conflated them
        // would be worse than a slow one.
        let per = 8 * 1024 * 1024;                       // 8MB each → the 64MB budget takes 8
        let kuris: Vec<String> = (0..32).map(|i| format!("blake3://{i:08x}")).collect();
        let refs: Vec<&str> = kuris.iter().map(|s| s.as_str()).collect();

        let resp = app_big(per, at_1030)
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let raw = body_of(resp).await;
        assert!(raw.len() <= MAX_BATCH_BYTES + per, "the byte budget did not bound the response");

        // parse_batch panics on a truncated frame — that IS the well-formedness assertion
        let (frames, statuses) = parse_batch_full(&raw);
        assert_eq!(frames.len(), refs.len(), "a requested kuri came back with no frame at all");
        let served = frames.iter().filter(|(_, b)| b.is_some()).count();
        let deferred = statuses.iter().filter(|(_, code)| *code == -2).count();
        assert!(served > 0 && deferred > 0, "the budget never engaged; widen the fixture");
        assert_eq!(served + deferred, refs.len(), "every kuri is either served or deferred");
        for (_k, bytes) in frames.iter().filter(|(_, b)| b.is_some()) {
            assert_eq!(bytes.as_ref().map(|b| b.len()), Some(per), "a frame was truncated mid-object");
        }
    }

    #[tokio::test]
    async fn batch_marks_a_miss_and_a_deferral_differently() {
        // They look the same to a length check and mean opposite things. Pinned directly, because the
        // whole recovery story rests on the caller being able to distinguish them.
        struct MissThenBig(usize);
        impl Backend for MissThenBig {
            fn resolve(&self, _b: &str, kuri: &Kuri) -> Resolution {
                if kuri.hash.starts_with("aa") { Resolution::Miss } else { Resolution::Serve(vec![b'x'; self.0]) }
            }
        }
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(MissThenBig(40 * 1024 * 1024))]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now: at_1030, store: None, mirror: None, viewers: ViewerTracker::new(), durable: true,
        };
        let app = build_router(Arc::new(state));
        let resp = app.oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK),
                                         &["blake3://aaaa", "blake3://bbbb", "blake3://cccc"]))
            .await.unwrap();
        let (_frames, statuses) = parse_batch_full(&body_of(resp).await);
        assert_eq!(statuses.iter().find(|(k, _)| k.ends_with("aaaa")).map(|(_, c)| *c), Some(-1),
                   "a genuine miss must stay -1");
        assert_eq!(statuses.iter().find(|(k, _)| k.ends_with("cccc")).map(|(_, c)| *c), Some(-2),
                   "an over-budget object must be -2, not -1 and not silence");
    }

    #[tokio::test]
    async fn an_oversized_object_is_reachable_even_behind_a_miss() {
        // The gate's repro. The guarantee "a single object larger than the budget is still served" used to
        // be keyed on `out.is_empty()`, so it held ONLY when the object was first in the request. A `-1`
        // miss costs ~20 bytes and makes `out` non-empty — so one miss ahead of a large object was enough
        // to drop it, with no marker, and a client re-asking in any order never fetched it.
        //
        // Keyed on `served_any` now, so a miss does not consume the allowance. Asserted with the miss
        // FIRST, which is the arrangement that was broken.
        struct MissThenHuge;
        impl Backend for MissThenHuge {
            fn resolve(&self, _b: &str, kuri: &Kuri) -> Resolution {
                if kuri.hash.starts_with("aa") {
                    Resolution::Miss
                } else {
                    Resolution::Serve(vec![b'x'; MAX_BATCH_BYTES + 16])
                }
            }
        }
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(MissThenHuge)]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now: at_1030, store: None, mirror: None, viewers: ViewerTracker::new(), durable: true,
        };
        let resp = build_router(Arc::new(state))
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK),
                               &["blake3://aaaa", "blake3://bbbb"])).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let (frames, statuses) = parse_batch_full(&body_of(resp).await);
        assert_eq!(frames.len(), 2, "the object behind the miss vanished with no frame");
        assert_eq!(statuses.iter().find(|(k, _)| k.ends_with("aaaa")).map(|(_, c)| *c), Some(-1));
        assert_eq!(frames.iter().find(|(k, _)| k.ends_with("bbbb"))
                       .and_then(|(_, b)| b.as_ref()).map(|b| b.len()),
                   Some(MAX_BATCH_BYTES + 16),
                   "an object larger than the whole budget was not served despite being first to serve");
    }

    #[tokio::test]
    async fn batch_still_serves_one_object_larger_than_the_whole_budget() {
        // Otherwise a single large blob is unfetchable by this route forever — a bound that turns into a
        // permanent refusal is not a bound, it is a hole in the API.
        let resp = app_big(MAX_BATCH_BYTES + 1024, at_1030)
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &["blake3://abab"]))
            .await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let frames = parse_batch(&body_of(resp).await);
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].1.as_ref().map(|b| b.len()), Some(MAX_BATCH_BYTES + 1024));
    }

    #[tokio::test]
    async fn batch_is_bounded_and_rejects_an_empty_ask() {
        let many: Vec<String> = (0..MAX_BATCH_KURIS + 1).map(|i| format!("blake3://{i:08x}")).collect();
        let refs: Vec<&str> = many.iter().map(|s| s.as_str()).collect();
        let over = app_echo(at_1030)
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &refs)).await.unwrap();
        assert_eq!(over.status(), StatusCode::BAD_REQUEST, "an unbounded list is an unbounded read");

        let empty = app_echo(at_1030)
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &[])).await.unwrap();
        assert_eq!(empty.status(), StatusCode::BAD_REQUEST);

        // positive control: one under the ceiling is fine, so the limit is a limit and not a wall
        let under: Vec<&str> = refs[..8].to_vec();
        let ok = app_echo(at_1030)
            .oneshot(batch_req("/BK/objects/batch", Some(GOLDEN_BOOK), &under)).await.unwrap();
        assert_eq!(ok.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn batch_needs_a_capability_at_all() {
        let resp = app_echo(at_1030)
            .oneshot(batch_req("/BK/objects/batch", None, &["blake3://abab"])).await.unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn the_kuri_header_cannot_read_a_file_outside_the_store() {
        // THE ARBITRARY-READ EXPLOIT, end to end. Proved live against an earlier revision of this PR: a
        // valid book-scoped capability plus `x-mnem-kuri: blake3:///<abs path>` returned 200 and the
        // file's bytes, because `PathBuf::join` with an absolute component discards everything left of
        // it. Pinned at the ROUTE, not only at `Kuri::parse`, because that is where it was reachable.
        let tmp = std::env::temp_dir().join(format!("mnem-esc-{}", std::process::id()));
        std::fs::create_dir_all(&tmp).unwrap();
        let secret = tmp.join("outside.txt");
        std::fs::write(&secret, b"SECRET BYTES OUTSIDE THE STORE").unwrap();
        let root = tmp.join("store");
        std::fs::create_dir_all(&root).unwrap();

        let app = app_accept(&root, at_1030);
        let resp = app
            .oneshot(req_kuri("/BK/objects/x", Some(GOLDEN_BOOK),
                              Some(&format!("blake3://{}", secret.display()))))
            .await
            .unwrap();
        assert_ne!(resp.status(), StatusCode::OK, "the store was escaped");
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[tokio::test]
    async fn the_kuri_header_cannot_traverse_into_another_books_namespace() {
        // THE CROSS-BOOK EXPLOIT, end to end. Also proved live: a BK-only grant, URL `/BK/objects/x`,
        // header naming `../../BK2/blake3/cd/cd/…` returned 200 with BK2's bytes — while a comment on
        // this very route asserted that a caller naming another book's kuri "reaches a MISS in this
        // book's namespace rather than that book's bytes". It did not.
        let tmp = std::env::temp_dir().join(format!("mnem-cross-{}", std::process::id()));
        let root = tmp.join("store");
        let other = root.join("BK2").join("blake3").join("cd").join("cd");
        std::fs::create_dir_all(&other).unwrap();
        std::fs::write(other.join("cdcd0000"), b"BK2 SEALED BYTES").unwrap();

        let app = app_accept(&root, at_1030);
        let resp = app
            .oneshot(req_kuri("/BK/objects/x", Some(GOLDEN_BOOK),
                              Some("blake3://../../BK2/blake3/cd/cd/cdcd0000")))
            .await
            .unwrap();
        assert_ne!(resp.status(), StatusCode::OK, "another book's bytes were served");
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[tokio::test]
    async fn a_malformed_kuri_header_is_the_callers_error_not_a_500() {
        // A client-supplied string must not raise the alarm a 5xx is: it blamed the minter for a value
        // the caller chose. The capability-supplied path keeps its 500 — that one IS the index's fault.
        let app = app_echo(at_1030);
        for bad in ["", "   ", "not-a-kuri", "*", "blake3://NOTHEX"] {
            let resp = app.clone()
                .oneshot(req_kuri("/BK/objects/x", Some(GOLDEN_BOOK), Some(bad)))
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "bad header {bad:?} did not give 400");
        }
    }

    #[tokio::test]
    async fn a_book_scoped_capability_serves_the_kuri_named_in_the_header() {
        // On `app_echo`, not the `Fixed` double: `Fixed` returns the same bytes for every kuri, so this
        // asserted a fixture constant and passed unchanged even if the header were ignored entirely.
        let app = app_echo(at_1030);
        let resp = app
            .oneshot(req_kuri("/BK/objects/anything", Some(GOLDEN_BOOK), Some(A_KURI)))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(body_of(resp).await, A_KURI.as_bytes());
    }

    #[tokio::test]
    async fn a_book_scoped_capability_serves_a_different_kuri_too() {
        // the whole point: one token, many objects, no re-negotiation between them. Asserted through the
        // ECHOING backend and on the BODY — asserting only the status passed even when the header was
        // ignored, which is the same weakness the escalation test had.
        let app = app_echo(at_1030);
        let resp = app
            .oneshot(req_kuri("/BK/objects/x", Some(GOLDEN_BOOK), Some("blake3://cdcdcdcd")))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(body_of(resp).await, b"blake3://cdcdcdcd");
    }

    #[tokio::test]
    async fn a_book_scoped_capability_without_the_kuri_header_is_400() {
        // it authorizes every object in the book, so "which one" is the caller's to state. Serving some
        // default would be a guess about what the client wanted.
        let app = app(Resolution::Serve(vec![1]), at_1030);
        let resp = app.oneshot(req_kuri("/BK/objects/x", Some(GOLDEN_BOOK), None)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    }

    #[tokio::test]
    async fn a_book_scoped_capability_for_another_book_is_still_403() {
        // breadth over objects must not become breadth over books
        let app = app(Resolution::Serve(vec![1]), at_1030);
        let resp = app
            .oneshot(req_kuri("/BK2/objects/x", Some(GOLDEN_BOOK), Some(A_KURI)))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn the_kuri_header_cannot_widen_a_per_object_capability() {
        // THE escalation this header would be if it were honoured for a per-object token: a reader
        // authorized for ONE object names a different one and is served it.
        //
        // Asserted through a backend that ECHOES THE KURI IT RESOLVED. The first version of this test
        // used the `Fixed` double, which returns the same bytes for every kuri — so it passed unchanged
        // when the header WAS honoured for every capability. The body is the only place the difference
        // is visible, so the body has to depend on the kuri.
        let app = app_echo(at_1030);
        let resp = app
            .oneshot(req_kuri("/BK/objects/x", Some(GOLDEN), Some("blake3://cdcdcdcd")))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(body_of(resp).await, A_KURI.as_bytes(),
                   "the header widened a per-object capability to another object");
    }

    #[tokio::test]
    async fn a_book_scoped_capability_serves_exactly_the_header_kuri() {
        // the positive half of the pair above: when the token IS book-scoped, the header decides.
        let app = app_echo(at_1030);
        let resp = app
            .oneshot(req_kuri("/BK/objects/x", Some(GOLDEN_BOOK), Some("blake3://cdcdcdcd")))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(body_of(resp).await, b"blake3://cdcdcdcd");
    }

    #[tokio::test]
    async fn an_expired_book_scoped_capability_is_403() {
        let expired = app(Resolution::Serve(vec![1]), at_9999);
        let resp = expired
            .oneshot(req_kuri("/BK/objects/x", Some(GOLDEN_BOOK), Some(A_KURI)))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn serves_authorized_bytes() {
        let app = app(Resolution::Serve(b"sealed bytes".to_vec()), at_1030);
        let resp = app.oneshot(req("/BK/objects/docs/a.txt", Some(GOLDEN))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(body_of(resp).await, b"sealed bytes");
    }

    #[tokio::test]
    async fn missing_capability_is_401() {
        let app = app(Resolution::Serve(vec![1]), at_1030);
        let resp = app.oneshot(req("/BK/objects/x", None)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn invalid_or_expired_capability_is_403() {
        let bad = app(Resolution::Serve(vec![1]), at_1030);
        assert_eq!(bad.oneshot(req("/BK/objects/x", Some("garbage"))).await.unwrap().status(),
                   StatusCode::FORBIDDEN);
        let expired = app(Resolution::Serve(vec![1]), at_9999); // golden exp=1060 < 9999
        assert_eq!(expired.oneshot(req("/BK/objects/x", Some(GOLDEN))).await.unwrap().status(),
                   StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn capability_for_another_book_is_403() {
        let app = app(Resolution::Serve(vec![1]), at_1030);
        let resp = app.oneshot(req("/OTHER/objects/x", Some(GOLDEN))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn gateway_miss_is_404() {
        let app = app(Resolution::Miss, at_1030);
        let resp = app.oneshot(req("/BK/objects/x", Some(GOLDEN))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn redirect_backend_is_302() {
        let app = app(Resolution::Redirect("https://signed.example/blob".into()), at_1030);
        let resp = app.oneshot(req("/BK/objects/x", Some(GOLDEN))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FOUND);
        assert_eq!(resp.headers().get(header::LOCATION).unwrap(), "https://signed.example/blob");
        let _ = KURI; // documented: the served kuri is the capability's, blake3://ab*32
    }

    // ---- private-GCS last mile: the index-supplied redirect ----

    // Mirrors `redirect_backend_is_302`, but the redirect is the index-minted signed URL the CLIENT
    // relays (header) on a gateway that holds NO copy (Miss) — the private-bucket serving path.
    #[tokio::test]
    async fn index_supplied_redirect_is_302() {
        let app = app(Resolution::Miss, at_1030);
        let resp = app
            .oneshot(req_redirect("/BK/objects/x", Some(GOLDEN), "https://signed.gcs/blob?sig=x"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FOUND);
        assert_eq!(resp.headers().get(header::LOCATION).unwrap(), "https://signed.gcs/blob?sig=x");
    }

    #[tokio::test]
    async fn index_redirect_still_runs_the_capability_gate_first() {
        // a relayed redirect does NOT bypass the gate: no/invalid cap → 401/403, wrong book → 403,
        // even though a redirect header is present and the gateway misses.
        let r = "https://signed.gcs/b";
        assert_eq!(
            app(Resolution::Miss, at_1030).oneshot(req_redirect("/BK/objects/x", None, r)).await.unwrap().status(),
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            app(Resolution::Miss, at_1030).oneshot(req_redirect("/BK/objects/x", Some("garbage"), r)).await.unwrap().status(),
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            app(Resolution::Miss, at_1030).oneshot(req_redirect("/OTHER/objects/x", Some(GOLDEN), r)).await.unwrap().status(),
            StatusCode::FORBIDDEN
        );
    }

    #[tokio::test]
    async fn non_https_index_redirect_is_not_relayed_404() {
        // the relay only honors absolute https targets — anything else falls through to the miss 404,
        // so the cap-gated relay can't be coerced into javascript:/data:/file:/http: schemes.
        for bad in ["http://nas.local/b", "javascript:alert(1)", "/local/path", "ftp://h/x"] {
            let resp = app(Resolution::Miss, at_1030)
                .oneshot(req_redirect("/BK/objects/x", Some(GOLDEN), bad))
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::NOT_FOUND, "should not relay {bad:?}");
        }
    }

    #[tokio::test]
    async fn local_bytes_win_over_an_index_redirect() {
        // local-first / sovereign: a held copy is served (200), the relayed redirect is ignored — the
        // redirect fires ONLY on a true miss.
        let app = app(Resolution::Serve(b"sealed bytes".to_vec()), at_1030);
        let resp = app
            .oneshot(req_redirect("/BK/objects/x", Some(GOLDEN), "https://signed.gcs/blob?sig=x"))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(body_of(resp).await, b"sealed bytes");
    }

    // ---- W1 over HTTP: the push-accept route ----

    #[tokio::test]
    async fn accept_stores_pushed_bytes_and_returns_the_derived_kuri() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let resp = app.oneshot(post_req("/BK/objects", Some(GOLDEN_WRITE_BOOK), b"pushed content".to_vec())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let kuri = String::from_utf8(body_of(resp).await).unwrap();
        assert_eq!(kuri, "blake3://eb06a2272e3f3935d334be66279d56fd962389a7536af67a4933d40bdea21b22");
        // the bytes are now in the per-book store — a fresh backend over the same root serves them
        let k = Kuri::parse(&kuri).unwrap();
        assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &k), Resolution::Serve(b"pushed content".to_vec()));
    }

    #[tokio::test]
    async fn accept_without_capability_is_401() {
        let dir = tempdir().unwrap();
        let resp = app_accept(dir.path(), at_1030).oneshot(post_req("/BK/objects", None, b"x".to_vec())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn accept_with_invalid_capability_is_403() {
        let dir = tempdir().unwrap();
        let resp = app_accept(dir.path(), at_1030).oneshot(post_req("/BK/objects", Some("garbage"), b"x".to_vec())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn accept_for_another_book_is_403() {
        let dir = tempdir().unwrap();
        let resp = app_accept(dir.path(), at_1030).oneshot(post_req("/OTHER/objects", Some(GOLDEN), b"x".to_vec())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn accept_on_a_read_only_node_is_503() {
        let state = AppState {
            gateway: Gateway::new(vec![]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now: at_1030,
            store: None, // read-only node: refuses pushes
            mirror: None,
            viewers: ViewerTracker::new(),
            durable: true,
        };
        let app = build_router(Arc::new(state));
        let resp = app.oneshot(post_req("/BK/objects", Some(GOLDEN_WRITE_BOOK), b"x".to_vec())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    }

    // ---- PLAT-2 live streaming: cap-gated push, public read ----

    #[tokio::test]
    async fn stream_put_segment_returns_kuri_and_public_get_serves_it() {
        let dir = tempdir().unwrap();
        let app = app_stream(dir.path(), at_1030);
        // streamer pushes a segment (cap-gated)
        let resp = app
            .clone()
            .oneshot(put_req("/BK/stream/s1/seg-00001.ts", Some(GOLDEN_WRITE_BOOK), b"pushed content".to_vec()))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        // .ts is content-addressed — the returned kuri is what the stream_session yObj records
        let kuri = String::from_utf8(body_of(resp).await).unwrap();
        assert_eq!(kuri, "blake3://eb06a2272e3f3935d334be66279d56fd962389a7536af67a4933d40bdea21b22");
        // ...and a sovereign copy landed in the local store under that kuri
        let k = Kuri::parse(&kuri).unwrap();
        assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &k), Resolution::Serve(b"pushed content".to_vec()));
        // anyone can GET it — no capability — with the immutable segment cache header
        let get = app.oneshot(req("/BK/stream/s1/seg-00001.ts", None)).await.unwrap();
        assert_eq!(get.status(), StatusCode::OK);
        assert_eq!(get.headers().get(header::CONTENT_TYPE).unwrap(), "video/mp2t");
        assert!(get.headers().get(header::CACHE_CONTROL).unwrap().to_str().unwrap().contains("immutable"));
        assert_eq!(body_of(get).await, b"pushed content");
    }

    #[tokio::test]
    async fn stream_playlist_is_public_and_near_zero_ttl() {
        let dir = tempdir().unwrap();
        let app = app_stream(dir.path(), at_1030);
        app.clone()
            .oneshot(put_req("/BK/stream/s1/live.m3u8", Some(GOLDEN), b"#EXTM3U\n".to_vec()))
            .await
            .unwrap();
        let get = app.oneshot(req("/BK/stream/s1/live.m3u8", None)).await.unwrap();
        assert_eq!(get.status(), StatusCode::OK);
        assert_eq!(get.headers().get(header::CONTENT_TYPE).unwrap(), "application/vnd.apple.mpegurl");
        assert_eq!(get.headers().get(header::CACHE_CONTROL).unwrap(), "public, max-age=2");
    }

    #[tokio::test]
    async fn stream_put_requires_capability_for_the_book() {
        let dir = tempdir().unwrap();
        let app = app_stream(dir.path(), at_1030);
        // no cap → 401
        assert_eq!(
            app.clone().oneshot(put_req("/BK/stream/s1/seg.ts", None, b"x".to_vec())).await.unwrap().status(),
            StatusCode::UNAUTHORIZED
        );
        // wrong book → 403
        assert_eq!(
            app.clone().oneshot(put_req("/OTHER/stream/s1/seg.ts", Some(GOLDEN), b"x".to_vec())).await.unwrap().status(),
            StatusCode::FORBIDDEN
        );
        // and nothing leaked into the public read side
        assert_eq!(
            app.oneshot(req("/BK/stream/s1/seg.ts", None)).await.unwrap().status(),
            StatusCode::NOT_FOUND
        );
    }

    #[tokio::test]
    async fn stream_put_rejects_unsafe_paths() {
        let dir = tempdir().unwrap();
        let app = app_stream(dir.path(), at_1030);
        assert_eq!(
            app.oneshot(put_req("/BK/stream/../escape", Some(GOLDEN), b"x".to_vec())).await.unwrap().status(),
            StatusCode::BAD_REQUEST
        );
    }

    #[tokio::test]
    async fn public_stream_get_cannot_read_the_sovereign_store() {
        // the capless public GET reads ONLY the mirror, never the LocalBackend content store — so a
        // sealed blob pushed via the authenticated accept route is NOT reachable through /stream.
        let dir = tempdir().unwrap();
        let app = app_stream(dir.path(), at_1030);
        // push a private sealed blob through the cap-gated accept route
        app.clone().oneshot(post_req("/BK/objects", Some(GOLDEN), b"private sealed".to_vec()))
            .await.unwrap();
        // its kuri = content_address("private sealed"); a public GET at that path must 404 (mirror miss)
        let k = content_address(b"private sealed");
        let hash = k.strip_prefix("blake3://").unwrap();
        let uri = format!("/BK/stream/{hash}"); // no cap
        assert_eq!(app.oneshot(req(&uri, None)).await.unwrap().status(), StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn stream_routes_are_503_without_a_mirror() {
        // the ordinary content gateway (no mirror) does not serve streaming
        let app = app(Resolution::Miss, at_1030);
        assert_eq!(
            app.clone().oneshot(put_req("/BK/stream/s1/seg.ts", Some(GOLDEN), b"x".to_vec())).await.unwrap().status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        assert_eq!(
            app.oneshot(req("/BK/stream/s1/seg.ts", None)).await.unwrap().status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
    }

    #[tokio::test]
    async fn viewers_endpoint_is_a_poll_as_heartbeat_counter() {
        let dir = tempdir().unwrap();
        let app = app_stream(dir.path(), at_1030); // Router clones share one Arc<AppState> → one tracker
        // a watch page heartbeats with a per-page nonce → counted; no-store so it bypasses the CDN
        let r1 = app.clone().oneshot(req("/BK/stream/s1/viewers?hb=1&c=aaa", None)).await.unwrap();
        assert_eq!(r1.status(), StatusCode::OK);
        assert_eq!(r1.headers().get(header::CACHE_CONTROL).unwrap(), "no-store");
        assert_eq!(r1.headers().get(header::CONTENT_TYPE).unwrap(), "application/json");
        assert_eq!(String::from_utf8(body_of(r1).await).unwrap(), r#"{"count":1}"#);
        // a second distinct client → 2
        let r2 = app.clone().oneshot(req("/BK/stream/s1/viewers?hb=1&c=bbb", None)).await.unwrap();
        assert_eq!(String::from_utf8(body_of(r2).await).unwrap(), r#"{"count":2}"#);
        // the LISTING page reads WITHOUT hb → it does not add itself as a viewer (still 2)
        let r3 = app.clone().oneshot(req("/BK/stream/s1/viewers", None)).await.unwrap();
        assert_eq!(String::from_utf8(body_of(r3).await).unwrap(), r#"{"count":2}"#);
        // a different session is isolated
        let r4 = app.oneshot(req("/BK/stream/s2/viewers", None)).await.unwrap();
        assert_eq!(String::from_utf8(body_of(r4).await).unwrap(), r#"{"count":0}"#);
    }

    // ---- the write verb (book-write plan W2) --------------------------------------------------------

    #[tokio::test]
    async fn accept_with_a_READ_token_is_403_and_stores_nothing() {
        let dir = tempdir().unwrap();
        for tok in [GOLDEN, GOLDEN_BOOK] {
            let resp = app_accept(dir.path(), at_1030)
                .oneshot(post_req("/BK/objects", Some(tok), b"pushed content".to_vec()))
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::FORBIDDEN, "a read token pushed an object");
        }
        let k = Kuri::parse("blake3://eb06a2272e3f3935d334be66279d56fd962389a7536af67a4933d40bdea21b22").unwrap();
        assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &k), Resolution::Miss);
    }

    #[tokio::test]
    async fn a_per_object_write_token_covers_only_its_own_object() {
        let dir = tempdir().unwrap();
        let resp = app_accept(dir.path(), at_1030)
            .oneshot(post_req("/BK/objects", Some(GOLDEN_WRITE_ONE), b"some other bytes".to_vec()))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn stream_put_with_a_READ_token_mirrors_but_stores_NOTHING() {
        // the second write route (#735 gate): until its minters issue write tokens (W4) it still mirrors on
        // a read token, but a read token must never reach the store the accept routes make durable
        let dir = tempdir().unwrap();
        let app = app_stream(dir.path(), at_1030);
        let resp = app
            .clone()
            .oneshot(put_req("/BK/stream/s1/seg-00001.ts", Some(GOLDEN), b"pushed content".to_vec()))
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let kuri = String::from_utf8(body_of(resp).await).unwrap();
        let k = Kuri::parse(&kuri).unwrap();
        assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &k), Resolution::Miss, "a read token reached the store");
        assert_eq!(body_of(app.oneshot(req("/BK/stream/s1/seg-00001.ts", None)).await.unwrap()).await, b"pushed content");
    }

    fn frames(objs: &[(&str, &[u8])]) -> Vec<u8> {
        let mut out = Vec::new();
        for (k, b) in objs {
            out.extend_from_slice(format!("{k} {}\n", b.len()).as_bytes());
            out.extend_from_slice(b);
        }
        out
    }

    #[tokio::test]
    async fn put_batch_stores_every_frame_and_answers_one_line_each() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let (a, b): (&[u8], &[u8]) = (b"alpha", b"beta");
        let (ka, kb) = (content_address(a), content_address(b));
        let body = frames(&[(&ka, a), (&kb, b)]);
        let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), body.clone())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(String::from_utf8(body_of(resp).await).unwrap(), format!("{ka} ok\n{kb} ok\n"));
        for (k, bytes) in [(&ka, a), (&kb, b)] {
            let kuri = Kuri::parse(k).unwrap();
            assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &kuri), Resolution::Serve(bytes.to_vec()));
        }
        let again = app.oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), body)).await.unwrap();
        assert_eq!(String::from_utf8(body_of(again).await).unwrap(), format!("{ka} held\n{kb} held\n"));
    }

    #[tokio::test]
    async fn put_batch_refuses_a_frame_whose_bytes_hash_elsewhere_and_stores_nothing_for_it() {
        let dir = tempdir().unwrap();
        let (good, evil): (&[u8], &[u8]) = (b"good", b"not what it says");
        let (kg, claimed) = (content_address(good), content_address(b"something else"));
        let body = frames(&[(&kg, good), (&claimed, evil)]);
        let resp = app_accept(dir.path(), at_1030).oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), body)).await.unwrap();
        assert_eq!(String::from_utf8(body_of(resp).await).unwrap(), format!("{kg} ok\n{claimed} mismatch\n"));
        let forged = Kuri::parse(&claimed).unwrap();
        assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &forged), Resolution::Miss);
        let evil_k = Kuri::parse(&content_address(evil)).unwrap();
        assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &evil_k), Resolution::Miss);
    }

    #[tokio::test]
    async fn put_batch_needs_a_BOOK_WRITE_token_and_a_well_formed_body() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let x: &[u8] = b"x";
        let body = frames(&[(&content_address(x), x)]);
        for tok in [GOLDEN, GOLDEN_BOOK, GOLDEN_WRITE_ONE] {
            let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(tok), body.clone())).await.unwrap();
            assert_eq!(resp.status(), StatusCode::FORBIDDEN, "a token that is not a book WRITE grant bulk-wrote");
        }
        let resp = app.clone().oneshot(post_req("/OTHER/objects/put", Some(GOLDEN_WRITE_BOOK), body.clone())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        let mut truncated = body.clone();
        truncated.pop();
        for bad in [truncated, b"not a frame".to_vec(), b"blake3://zz 1\nx".to_vec()] {
            let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), bad)).await.unwrap();
            assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        }
        assert!(std::fs::read_dir(dir.path()).map(|mut d| d.next().is_none()).unwrap_or(true), "a refused request stored something");
    }

    #[tokio::test]
    async fn put_batch_REPORTS_a_frame_it_could_not_store() {
        // a directory where the object belongs: the write fails, and the response must say so (#736 gate)
        let dir = tempdir().unwrap();
        let x: &[u8] = b"cannot land";
        let kx = content_address(x);
        let k = Kuri::parse(&kx).unwrap();
        let h = &k.hash;
        std::fs::create_dir_all(dir.path().join("BK").join(&k.scheme).join(&h[0..2]).join(&h[2..4]).join(h)).unwrap();
        let resp = app_accept(dir.path(), at_1030)
            .oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), frames(&[(&kx, x)])))
            .await
            .unwrap();
        assert_eq!(String::from_utf8(body_of(resp).await).unwrap(), format!("{kx} failed\n"));
    }

    #[tokio::test]
    async fn put_batch_takes_a_level_larger_than_the_default_body_limit_and_refuses_one_over_its_own() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let big = vec![7u8; 3 * 1024 * 1024];                      // over axum's 2 MB default
        let kb = content_address(&big);
        let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), frames(&[(&kb, &big)]))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK, "a real level over 2 MB was refused");
        let huge = vec![1u8; MAX_PUT_BYTES + 1];
        let kh = content_address(&huge);
        let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), frames(&[(&kh, &huge)]))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::PAYLOAD_TOO_LARGE);
        // …and without a capability it is refused before the body is read
        let resp = app.oneshot(post_req("/BK/objects/put", None, frames(&[(&kh, &huge)]))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn put_batch_refuses_too_many_frames_an_empty_body_and_a_signed_length() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let tiny: &[u8] = b"t";
        let kt = content_address(tiny);
        let many: Vec<(&str, &[u8])> = (0..MAX_PUT_FRAMES + 1).map(|_| (kt.as_str(), tiny)).collect();
        let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), frames(&many))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::PAYLOAD_TOO_LARGE);
        for bad in [Vec::new(), format!("{kt} +1\nt").into_bytes()] {
            let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), bad)).await.unwrap();
            assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        }
    }

    #[tokio::test]
    async fn a_node_WITHOUT_a_durable_root_refuses_writes_it_could_only_keep_in_ram() {
        // #737 gate: the tenant's MS_STORE_ROOT is /tmp. Answering `ok` there lets a commit anchor over bytes
        // that vanish on the next recycle; a 503 sends the writer back to its signed PUT into the bucket.
        let dir = tempdir().unwrap();
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(LocalBackend::new(dir.path()))]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now: at_1030,
            store: Some(LocalBackend::new(dir.path())),
            mirror: None,
            viewers: ViewerTracker::new(),
            durable: false,
        };
        let app = build_router(Arc::new(state));
        let x: &[u8] = b"would live in ram";
        let kx = content_address(x);
        let one = app.clone().oneshot(post_req("/BK/objects", Some(GOLDEN_WRITE_BOOK), x.to_vec())).await.unwrap();
        assert_eq!(one.status(), StatusCode::SERVICE_UNAVAILABLE);
        let bulk = app.oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), frames(&[(&kx, x)]))).await.unwrap();
        assert_eq!(bulk.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(LocalBackend::new(dir.path()).resolve("BK", &Kuri::parse(&kx).unwrap()), Resolution::Miss);
    }

    // ---- ORDERED BULK ACCEPT: every level in ONE request, in order ---------------------------------

    /// A `put-levels` body: each level's frames, levels joined by the barrier line.
    fn level_body(levels: &[&[(&str, &[u8])]]) -> Vec<u8> {
        let mut out = Vec::new();
        for (n, level) in levels.iter().enumerate() {
            if n > 0 {
                out.extend_from_slice(LEVEL_BARRIER);
            }
            out.extend(frames(level));
        }
        out
    }

    fn stored(root: &std::path::Path, k: &str) -> bool {
        LocalBackend::new(root).resolve("BK", &Kuri::parse(k).unwrap()) != Resolution::Miss
    }

    /// Every object file under the store — so a test sees ANYTHING written, not only what it asks about.
    fn files_under(root: &std::path::Path) -> Vec<std::path::PathBuf> {
        let mut out = Vec::new();
        let mut stack = vec![root.to_path_buf()];
        while let Some(d) = stack.pop() {
            for e in std::fs::read_dir(&d).into_iter().flatten().flatten() {
                let p = e.path();
                if p.is_dir() { stack.push(p) } else { out.push(p) }
            }
        }
        out
    }

    #[tokio::test]
    async fn put_levels_writes_every_level_and_answers_each_frame_in_body_order() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let objs: Vec<Vec<u8>> = (0..5).map(|i| format!("object {i}").into_bytes()).collect();
        let ks: Vec<String> = objs.iter().map(|o| content_address(o)).collect();
        let l0: Vec<(&str, &[u8])> = vec![(&ks[0], &objs[0]), (&ks[1], &objs[1]), (&ks[2], &objs[2])];
        let l1: Vec<(&str, &[u8])> = vec![(&ks[3], &objs[3])];
        let l2: Vec<(&str, &[u8])> = vec![(&ks[4], &objs[4])];
        let body = level_body(&[&l0, &l1, &l2]);
        let resp = app.clone().oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), body.clone())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let want: String = ks.iter().map(|k| format!("{k} ok\n")).collect();
        assert_eq!(String::from_utf8(body_of(resp).await).unwrap(), want);
        assert!(ks.iter().all(|k| stored(dir.path(), k)));
        // HELD is success: a re-send writes every level again and answers held throughout, nothing skipped
        let again = app.oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), body)).await.unwrap();
        let want: String = ks.iter().map(|k| format!("{k} held\n")).collect();
        assert_eq!(String::from_utf8(body_of(again).await).unwrap(), want);
    }

    #[tokio::test]
    async fn put_levels_stores_NOTHING_above_a_level_that_did_not_fully_land() {
        // #724: a present folder must mean a complete subtree. Level 1 holds a forged frame; level 1's other
        // frames still land (they name nothing above them), and NOTHING of levels 2 and 3 is written.
        for failure in ["mismatch", "failed"] {
            let dir = tempdir().unwrap();
            let (a, b, c, d, e): (&[u8], &[u8], &[u8], &[u8], &[u8]) = (b"leaf a", b"leaf b", b"sibling", b"folder", b"root");
            let (ka, kb, kc, kd, ke) = (content_address(a), content_address(b), content_address(c), content_address(d), content_address(e));
            let (bad_k, bad_bytes): (String, &[u8]) = if failure == "mismatch" {
                (content_address(b"what it claims"), b"what it is")
            } else {
                // a directory where the object belongs: the write fails (as in put_batch_REPORTS…)
                let x: &[u8] = b"cannot land here";
                let kx = content_address(x);
                let k = Kuri::parse(&kx).unwrap();
                let h = &k.hash;
                std::fs::create_dir_all(dir.path().join("BK").join(&k.scheme).join(&h[0..2]).join(&h[2..4]).join(h)).unwrap();
                (kx, x)
            };
            let l0: Vec<(&str, &[u8])> = vec![(&ka, a), (&kb, b)];
            let l1: Vec<(&str, &[u8])> = vec![(&bad_k, bad_bytes), (&kc, c)];
            let l2: Vec<(&str, &[u8])> = vec![(&kd, d)];
            let l3: Vec<(&str, &[u8])> = vec![(&ke, e)];
            let resp = app_accept(dir.path(), at_1030)
                .oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), level_body(&[&l0, &l1, &l2, &l3])))
                .await
                .unwrap();
            assert_eq!(resp.status(), StatusCode::OK);
            assert_eq!(
                String::from_utf8(body_of(resp).await).unwrap(),
                format!("{ka} ok\n{kb} ok\n{bad_k} {failure}\n{kc} ok\n{kd} skipped\n{ke} skipped\n"),
            );
            assert!(stored(dir.path(), &ka) && stored(dir.path(), &kb) && stored(dir.path(), &kc));
            assert!(!stored(dir.path(), &kd) && !stored(dir.path(), &ke), "{failure}: a level above the failure was written");
            let written = files_under(dir.path()).len();
            assert_eq!(written, 3, "{failure}: exactly levels 0 and 1's good frames are on disk");
        }
    }

    #[tokio::test]
    async fn put_levels_is_gated_and_limited_exactly_like_put() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let x: &[u8] = b"x";
        let kx = content_address(x);
        let one: Vec<(&str, &[u8])> = vec![(&kx, x)];
        let body = level_body(&[&one, &one]);
        let resp = app.clone().oneshot(post_req("/BK/objects/put-levels", None, body.clone())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        for tok in [GOLDEN, GOLDEN_BOOK, GOLDEN_WRITE_ONE] {
            let resp = app.clone().oneshot(post_req("/BK/objects/put-levels", Some(tok), body.clone())).await.unwrap();
            assert_eq!(resp.status(), StatusCode::FORBIDDEN, "a token that is not a book WRITE grant bulk-wrote");
        }
        let resp = app.clone().oneshot(post_req("/OTHER/objects/put-levels", Some(GOLDEN_WRITE_BOOK), body.clone())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        let resp = app.clone().oneshot(post_req("/BK/objects/put-levels", Some("v1.garbage.sig"), body.clone())).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        let expired = app_accept(dir.path(), at_9999).oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), body.clone())).await.unwrap();
        assert_eq!(expired.status(), StatusCode::FORBIDDEN);
        // the byte limit covers the whole request, not one level
        let half = vec![3u8; MAX_PUT_BYTES / 2 + 1];
        let kh = content_address(&half);
        let lh: Vec<(&str, &[u8])> = vec![(&kh, &half)];
        let resp = app.clone().oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), level_body(&[&lh, &lh]))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::PAYLOAD_TOO_LARGE);
        // …and so does the frame limit: MAX_PUT_FRAMES + 1 spread over two levels
        let tiny: &[u8] = b"t";
        let kt = content_address(tiny);
        let many: Vec<(&str, &[u8])> = (0..MAX_PUT_FRAMES / 2 + 1).map(|_| (kt.as_str(), tiny)).collect();
        let resp = app.clone().oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), level_body(&[&many, &many]))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::PAYLOAD_TOO_LARGE);
        assert!(files_under(dir.path()).is_empty(), "a refused request stored something");
        // not durable → 503, nothing stored
        let state = AppState {
            gateway: Gateway::new(vec![Box::new(LocalBackend::new(dir.path()))]),
            verifier: CapabilityVerifier::new([b'0'; 32]),
            now: at_1030,
            store: Some(LocalBackend::new(dir.path())),
            mirror: None,
            viewers: ViewerTracker::new(),
            durable: false,
        };
        let ram = build_router(Arc::new(state)).oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), body)).await.unwrap();
        assert_eq!(ram.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert!(files_under(dir.path()).is_empty());
    }

    #[tokio::test]
    async fn put_levels_refuses_a_malformed_barrier_and_put_refuses_any_barrier() {
        let dir = tempdir().unwrap();
        let app = app_accept(dir.path(), at_1030);
        let x: &[u8] = b"x";
        let f = frames(&[(&content_address(x), x)]);
        let cat = |parts: &[&[u8]]| parts.concat();
        let bad: Vec<Vec<u8>> = vec![
            Vec::new(),                                   // empty body
            LEVEL_BARRIER.to_vec(),                       // only a barrier
            cat(&[LEVEL_BARRIER, &f]),                    // leading barrier
            cat(&[&f, LEVEL_BARRIER]),                    // trailing barrier
            cat(&[&f, LEVEL_BARRIER, LEVEL_BARRIER, &f]), // an empty level
            cat(&[&f, b"--", &f]),                        // a barrier without its newline
            cat(&[&f, b"-- \n", &f]),                     // …or with anything else on the line
            cat(&[&f, b"---\n", &f]),
            cat(&[&f, LEVEL_BARRIER, b"not a frame"]),    // a malformed frame after a good level
        ];
        for body in bad {
            let resp = app.clone().oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), body.clone())).await.unwrap();
            assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "accepted {:?}", String::from_utf8_lossy(&body));
        }
        // the unordered route never reads a barrier as one: a two-level body is malformed there
        let resp = app.clone().oneshot(post_req("/BK/objects/put", Some(GOLDEN_WRITE_BOOK), cat(&[&f, LEVEL_BARRIER, &f]))).await.unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        assert!(files_under(dir.path()).is_empty(), "a refused request stored something");
        // a frame whose BYTES begin with the barrier is still one frame: the barrier is only read at a boundary
        let tricky: &[u8] = b"--\nlooks like a barrier";
        let kt = content_address(tricky);
        let resp = app.oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), frames(&[(&kt, tricky)]))).await.unwrap();
        assert_eq!(String::from_utf8(body_of(resp).await).unwrap(), format!("{kt} ok\n"));
    }

    #[tokio::test]
    async fn put_levels_orders_levels_wider_than_one_fanout_chunk() {
        // a level of more than BATCH_FANOUT frames is written in several chunks; the next level still waits
        // for ALL of them, and a failure in the LAST chunk still stops the next level.
        let dir = tempdir().unwrap();
        let n = BATCH_FANOUT * 2 + 3;
        let objs: Vec<Vec<u8>> = (0..n).map(|i| format!("wide {i}").into_bytes()).collect();
        let ks: Vec<String> = objs.iter().map(|o| content_address(o)).collect();
        let mut l0: Vec<(&str, &[u8])> = ks.iter().zip(&objs).map(|(k, o)| (k.as_str(), o.as_slice())).collect();
        let forged = content_address(b"claimed");
        l0.push((&forged, b"actual"));
        let top: &[u8] = b"above the wide level";
        let kt = content_address(top);
        let l1: Vec<(&str, &[u8])> = vec![(&kt, top)];
        let resp = app_accept(dir.path(), at_1030)
            .oneshot(post_req("/BK/objects/put-levels", Some(GOLDEN_WRITE_BOOK), level_body(&[&l0, &l1])))
            .await
            .unwrap();
        let text = String::from_utf8(body_of(resp).await).unwrap();
        let lines: Vec<&str> = text.lines().collect();
        assert_eq!(lines.len(), n + 2);
        assert_eq!(lines[n], format!("{forged} mismatch"));
        assert_eq!(lines[n + 1], format!("{kt} skipped"));
        assert!(ks.iter().all(|k| stored(dir.path(), k)));
        assert!(!stored(dir.path(), &kt));
    }
}
