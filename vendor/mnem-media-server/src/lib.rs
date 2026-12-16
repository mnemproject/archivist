//! mnem-media-server — the content gateway.
//!
//! One stable surface (`http://localhost:8066/<bookUUID>/objects/<path>`) over pluggable backends:
//! the local content store, a local-network content repository, or remote GCS. Given an authorized
//! kuri it locates the bytes and either SERVES them (local / LAN) or REDIRECTS to them (a signed GCS
//! URL) — so the permalink (and its QR) stay stable while the bytes migrate local ↔ LAN ↔ GCS.
//!
//! The gateway is the *muscle*: kuri → bytes, across backends. The *brain* (resolving a logical
//! `<book>/objects/<path>` → kuri and authorizing the read) is the archivist's index, which hands the
//! gateway an authorized kuri plus a short-TTL capability. Content is sealed at rest, so the gateway
//! only ever moves ciphertext; decryption is the client's (the content key, granted off-band).
//!
//! This module is the backend-resolution core; `capability` is the gate that authorizes a serve. The
//! backends — `LocalBackend` (store / LAN mount, served) and `RemoteBackend` (LAN HTTP repo / GCS
//! mirror, redirected) — are assembled into a `Gateway` by `GatewayConfig` in policy order
//! (local → LAN mount → remote). The Axum HTTP layer (`http`) turns a `Resolution` into a 200 / 302 / 404.

pub mod capability;
pub mod http;
pub mod reqauth;
pub mod stream;

use std::fs;
use std::path::{Path, PathBuf};

/// A content address: `<scheme>://<hash>` (e.g. `blake3://<hex>`) — the archivist's kuri form.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Kuri {
    pub scheme: String,
    pub hash: String,
}

#[derive(Debug, PartialEq, Eq)]
pub enum KuriError {
    /// Not a `<scheme>://<hash>` kuri (e.g. a bare digest).
    Malformed(String),
}

/// Is `seg` usable as ONE path/URL segment — no separator, no traversal, no escape?
///
/// The BOOK half of the same boundary `Kuri::parse` guards. Both backends interpolate the book id into a
/// location right beside the hash (`root.join(book_uuid)…`, `format!("{base}/{book_uuid}/…")`), so it is
/// the other request-controlled string reaching a join. It arrives from the URL and is checked against the
/// capability, which makes an exploit harder than the hash was — the caller would need a capability minted
/// for the malicious id — but "harder" is not the property to rely on when the check costs one function.
/// A book-scoped capability raises the stakes from one object to a whole book, so it is constrained here,
/// at the joins, where every backend present and future is covered by construction.
///
/// Deliberately a SEGMENT rule rather than a uuid rule: book ids in this estate are not all uuids
/// (`feed-book`, `book-1`), and a constraint that refuses a legitimate id is an outage, not a fix.
pub fn is_safe_segment(seg: &str) -> bool {
    !seg.is_empty()
        && seg != "."
        && seg != ".."
        && !seg.contains('/')
        && !seg.contains('\\')
        && !seg.contains('\0')
        // `?` and `#` END a path in a URL exactly as `/` divides it, and `RemoteBackend::url_for` is a
        // URL join. `BK?x=1` would otherwise become `…/base/BK?x=1/blake3/…`, which the mirror reads as
        // `/base/BK` with the rest as a query — a 302 the client truncates, so a readable object misses.
        // Not an escalation (truncation can only shorten a path, never append) but the rule already
        // rejects `/` under this same threat model, so admitting these was inconsistent with itself.
        && !seg.contains('?')
        && !seg.contains('#')
        && !seg.contains(' ')
}

impl Kuri {
    /// Parse a `<scheme>://<hash>` kuri; rejects a bare digest, an empty half, or ANY character that is
    /// not part of a content address.
    ///
    /// THE CHARACTER SET IS A SECURITY BOUNDARY, not tidiness. Both backends build a location by
    /// interpolating `hash` into a path — `LocalBackend::path_for` does
    /// `root.join(book).join(scheme).join(&h[0..2]).join(&h[2..4]).join(h)`, and **`PathBuf::join` with an
    /// ABSOLUTE component discards everything to its left**, while `RemoteBackend::url_for` formats it
    /// into a URL where `../` traverses. An unconstrained hash is therefore an arbitrary read:
    ///
    ///   · `blake3:///etc/passwd`            → the join collapses to `/etc/passwd`;
    ///   · `blake3://../../OTHER-BOOK/…`     → escapes this book's namespace into another's.
    ///
    /// That was latent and unreachable while the kuri came only from the index-minted capability, which
    /// always names a real content address. It became reachable the moment a caller could supply one (the
    /// `x-mnem-kuri` header a book-scoped capability needs), and the fix belongs HERE rather than at the
    /// call site so every backend, present and future, is covered by construction.
    ///
    /// `scheme` is checked for the same reason: `split_once("://")` puts everything before the first
    /// `://` into it, so `a/b://cafe` would otherwise smuggle a separator through that field instead.
    ///
    /// Lowercase hex ONLY, because that is exactly what the estate produces — `content_address` and the
    /// Python `content.store.blake3_kuri` both emit `hexdigest()`. Anything else is not a kuri this
    /// system can have minted.
    pub fn parse(s: &str) -> Result<Kuri, KuriError> {
        match s.split_once("://") {
            Some((scheme, hash))
                if !scheme.is_empty()
                    && !hash.is_empty()
                    && scheme.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
                    && hash.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) =>
            {
                Ok(Kuri { scheme: scheme.to_string(), hash: hash.to_string() })
            }
            _ => Err(KuriError::Malformed(s.to_string())),
        }
    }
}

/// The content address of `bytes` — the archivist's kuri form `blake3://<hex>`. Byte-identical to the
/// Python `content.store.blake3_kuri`, so a kuri computed here matches one computed by the archiver (the
/// cross-language content-address contract that makes a pushed blob self-validating).
pub fn content_address(bytes: &[u8]) -> String {
    format!("blake3://{}", blake3::hash(bytes).to_hex())
}

/// What a backend returns for a kuri: serve these bytes, redirect to this URL, or "not here".
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Resolution {
    /// The backend holds the bytes and the gateway should stream them (local / LAN).
    Serve(Vec<u8>),
    /// The bytes live remotely; redirect the client to this URL (e.g. a signed GCS URL).
    Redirect(String),
    /// This backend does not hold the kuri — try the next one.
    Miss,
}

/// What a backend can say about a kuri's LENGTH **without reading its bytes**.
///
/// This exists so the batch route can decide which objects fit its response budget BEFORE reading any
/// of them. Resolving an object in order to discover it does not fit reads it off the store in full and
/// throws it away — on a bucket-backed mount that is real egress bought by a caller who never sees it.
/// A stat is orders of magnitude cheaper than a read, and it is the only way to make that decision
/// honestly.
///
/// The three cases MIRROR `Resolution`'s, deliberately: `Gateway::size` walks the backend chain by the
/// same rule `Gateway::resolve` does, so a `Miss` here means what a `Miss` there means. Getting this
/// wrong in either direction is a correctness bug, not a slow path — a `Miss` for something the gateway
/// would serve reports the object absent, and an `Unknown` for something it would miss buys a wasted read.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SizeHint {
    /// This backend holds it, and it is exactly this many bytes.
    Known(u64),
    /// This backend answers for it but cannot give a length without doing a `resolve`'s work — a
    /// redirect holds no bytes to measure, and a backend that has not implemented `size` cannot say.
    /// The caller must resolve it to find out; this is the SAFE answer, never a wrong one.
    Unknown,
    /// This backend does not hold it — ask the next one, exactly as `resolve` does.
    Miss,
}

/// A place content bytes might live. Implementations: `LocalBackend` now; LAN repo + GCS next.
/// `Send + Sync` so the `Gateway` can live in shared async server state (the HTTP layer).
pub trait Backend: Send + Sync {
    /// Locate a kuri for a given book. Storage is namespaced PER BOOK (the bookUUID), so the same kuri
    /// in two books resolves to two isolated blobs — matching the archivist's per-book content store.
    fn resolve(&self, book_uuid: &str, kuri: &Kuri) -> Resolution;

    /// How many bytes `resolve` would serve, if this backend can say so without reading them.
    ///
    /// Defaults to `Unknown`, which is why it is safe to add: a backend that does not override this
    /// makes the batch route resolve-then-measure for its objects — exactly the behaviour before this
    /// method existed. Only an override can make the batch cheaper, and only a WRONG override can make
    /// it incorrect. An override must agree with `resolve` on whether it holds the kuri at all: return
    /// `Miss` in precisely the cases `resolve` returns `Resolution::Miss`.
    fn size(&self, _book_uuid: &str, _kuri: &Kuri) -> SizeHint {
        SizeHint::Unknown
    }
}

/// The local content store: bytes at `<root>/<bookUUID>/<scheme>/<ab>/<cd>/<hash>` — the *same* per-book
/// namespaced + sharded layout the archivist's `LocalDirBackend` writes (each book under its own
/// bookUUID), so the gateway serves exactly what the archiver stored for that book.
pub struct LocalBackend {
    root: PathBuf,
}

impl LocalBackend {
    pub fn new(root: impl AsRef<Path>) -> Self {
        LocalBackend { root: root.as_ref().to_path_buf() }
    }

    fn path_for(&self, book_uuid: &str, kuri: &Kuri) -> Option<PathBuf> {
        let h = &kuri.hash;
        if h.len() < 4 || !is_safe_segment(book_uuid) {
            return None; // too short to shard / not a usable book id — treat as a miss
        }
        Some(self.root.join(book_uuid).join(&kuri.scheme).join(&h[0..2]).join(&h[2..4]).join(h))
    }

    /// Is `kuri` already held for `book_uuid`?
    pub fn has(&self, book_uuid: &str, kuri: &Kuri) -> bool {
        self.path_for(book_uuid, kuri).map(|p| p.exists()).unwrap_or(false)
    }

    /// Store `bytes` for `book_uuid` under `kuri` (the per-book sharded layout). Idempotent — returns
    /// `Ok(false)` if already present, `Ok(true)` if newly written. The caller is responsible for
    /// verifying `bytes` content-address to `kuri` (the accept route derives the kuri from the bytes, so
    /// the write is self-validating).
    ///
    /// **DURABLE, OR AN ERROR.** Written `create_new` → `write_all` → `sync_all`. On the gcsfuse mount this
    /// store points at in production (`MS_DURABLE_ROOT`), the object is uploaded on `fsync`/close and a failed
    /// upload is reported THERE — and `fs::write` drops a close error, so the version before this reported
    /// success for bytes that never reached the bucket.
    ///
    /// **ANY WRITE OR SYNC ERROR IS A FAILURE, AND NOTHING IS REMOVED.** Two tempting recoveries are both
    /// wrong on gcsfuse: re-stat'ing after a failed sync sees the LOCAL inode at full size, so it would
    /// report a failed upload as success; and unlinking "our" file after a failure could delete the object
    /// another instance just stored under the same kuri. The caller reports the write failed and the writer
    /// retries or falls back; a later attempt finds the object present and succeeds.
    ///
    /// An object already present at the right size is success (`Ok(false)`) — **only once it is synced.**
    /// On gcsfuse a write whose upload FAILED leaves a local inode at full size, so the retry's presence
    /// check sees exactly the object it has to re-upload (the #736 gate); on a local disk a crash between
    /// the write and the sync leaves the same. So "held" first `fsync`s what it found — a clean object makes
    /// that a no-op, a dirty one is uploaded now or reported failed. One present at another size is not the
    /// object and is an error rather than a silent pass.
    pub fn store(&self, book_uuid: &str, kuri: &Kuri, bytes: &[u8]) -> std::io::Result<bool> {
        use std::io::Write;
        let path = self
            .path_for(book_uuid, kuri)
            .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::InvalidInput, "bad kuri or book"))?;
        // ONE WRITER PER PATH IN THIS PROCESS: a second request for the same kuri must not see the first's
        // in-flight file at full size (written, not yet uploaded) and report it stored. Across instances
        // the bucket's create precondition decides, and the loser's sync fails — reported, retried.
        let _one_writer = path_stripe(&path).lock().unwrap_or_else(|p| p.into_inner());
        if Self::holds(&path, bytes.len()) {
            Self::sync_existing(&path)?;
            return Ok(false);
        }
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let mut file = match fs::OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(f) => f,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                if !Self::holds(&path, bytes.len()) {
                    return Err(e);
                }
                Self::sync_existing(&path)?;
                return Ok(false);
            }
            Err(e) => return Err(e),
        };
        file.write_all(bytes)?;
        file.sync_all()?;
        Ok(true)
    }

    /// Present at exactly `len` bytes. An object of any other size under a content address is not the
    /// object, so it does not count as held.
    /// `fsync` an object found in place, so "held" is never a claim about bytes that are only local.
    fn sync_existing(path: &Path) -> std::io::Result<()> {
        fs::File::open(path)?.sync_all()
    }

    fn holds(path: &Path, len: usize) -> bool {
        fs::metadata(path).map(|m| m.is_file() && m.len() == len as u64).unwrap_or(false)
    }
}

/// The lock for writes to `path` — one of a fixed set, chosen by the path's hash, so the set of locks
/// stays bounded however many objects are written.
fn path_stripe(path: &Path) -> &'static std::sync::Mutex<()> {
    use std::hash::{Hash, Hasher};
    static STRIPES: std::sync::OnceLock<Vec<std::sync::Mutex<()>>> = std::sync::OnceLock::new();
    let stripes = STRIPES.get_or_init(|| (0..64).map(|_| std::sync::Mutex::new(())).collect());
    let mut h = std::collections::hash_map::DefaultHasher::new();
    path.hash(&mut h);
    &stripes[(h.finish() as usize) % stripes.len()]
}

/// `MS_DURABLE_ROOT` must be one of the roots reads are served from, or an object accepted there could not
/// be read back through this server — the read-back a committer does before it anchors would miss, every
/// time. `Err` names the misconfiguration; the binary refuses to start on it.
/// Where the accept routes write: the durable root when one is set, else the local store.
pub fn accept_root(durable: Option<String>, store_root: String) -> String {
    durable.filter(|d| !d.is_empty()).unwrap_or(store_root)
}

/// The PUBLIC stream mirror must not overlap a content root. `stream_put` writes the mirror at any safe
/// relative path, on a read token until the book-write plan's W4 — so a mirror that is, contains, or sits
/// inside a content root would let a listener overwrite content objects. (Two mounts of the SAME bucket
/// at different paths are invisible to this check; the deploy gate says the mirror is its own bucket.)
pub fn check_mirror_dir(mirror: Option<&str>, roots: &[&str]) -> Result<(), String> {
    let Some(m) = mirror else { return Ok(()) };
    let norm = |p: &str| p.trim_end_matches('/').to_string();
    let m = norm(m);
    for r in roots.iter().map(|r| norm(r)) {
        if m == r || m.starts_with(&format!("{r}/")) || r.starts_with(&format!("{m}/")) {
            return Err(format!("MS_STREAM_MIRROR_DIR={m} overlaps the content root {r}"));
        }
    }
    Ok(())
}

pub fn check_durable_root(durable: Option<&str>, store_root: &str, lan_root: Option<&str>) -> Result<(), String> {
    match durable {
        Some(d) if d != store_root && Some(d) != lan_root => Err(format!(
            "MS_DURABLE_ROOT={d} is neither MS_STORE_ROOT nor MS_LAN_ROOT, so objects accepted there could \
             not be read back through this server"
        )),
        _ => Ok(()),
    }
}

impl Backend for LocalBackend {
    fn resolve(&self, book_uuid: &str, kuri: &Kuri) -> Resolution {
        match self.path_for(book_uuid, kuri).and_then(|p| fs::read(p).ok()) {
            Some(bytes) => Resolution::Serve(bytes),
            None => Resolution::Miss,
        }
    }

    /// A `metadata` stat, which is the whole point: on the gcsfuse mount this backend is pointed at in
    /// production, a stat is a HEAD and a read is the object.
    ///
    /// `Miss` here matches `resolve`'s `Miss` — both are "the path does not answer" — but they are two
    /// separate syscalls, so an object that appears between the stat and the read is reported absent for
    /// this request. That is honest rather than wrong: the caller's answer to "absent" is its per-object
    /// path, which reads it successfully. A content-addressed store never rewrites or unlinks a live
    /// object, so the reverse (stat says present, read fails) is not a case this store produces.
    fn size(&self, book_uuid: &str, kuri: &Kuri) -> SizeHint {
        match self.path_for(book_uuid, kuri).and_then(|p| fs::metadata(p).ok()) {
            Some(m) => SizeHint::Known(m.len()),
            None => SizeHint::Miss,
        }
    }
}

/// A remote content repository addressed over HTTP — a local-network content server or a GCS bucket
/// mirror. Maps a kuri to `<base>/<scheme>/<ab>/<cd>/<hash>` (the SAME sharded layout `LocalBackend`
/// uses, so a LAN/GCS mirror of the store is addressable by the same kuri) and REDIRECTS the client
/// there — the gateway never proxies large blobs over its own pipe, and the permalink stays stable as
/// bytes migrate local ↔ LAN ↔ GCS. Placed AFTER the local backends in the chain (local/sovereign
/// first, remote last), so it only fires when the bytes aren't held locally.
///
/// This covers a LAN HTTP repo and a public / mirror GCS path. For a PRIVATE GCS bucket the redirect
/// target must be a per-object SIGNED URL; minting that (with the service-account credentials) belongs
/// with the index — the brain that already holds creds + authorizes the read — not this thin gateway.
/// So a private bucket is served WITHOUT this backend: the index returns the signed URL alongside the
/// capability, the client relays it, and the HTTP layer 302s to it on a miss (see `http`'s
/// `x-mnem-redirect` relay). (A LAN repo exposed as a mounted filesystem needs no remote backend at all
/// — point a second `LocalBackend` at the mount root.)
pub struct RemoteBackend {
    base_url: String,
}

impl RemoteBackend {
    pub fn new(base_url: impl Into<String>) -> Self {
        let mut base = base_url.into();
        while base.ends_with('/') {
            base.pop(); // normalize: no trailing slash, so the join is exact
        }
        RemoteBackend { base_url: base }
    }

    fn url_for(&self, book_uuid: &str, kuri: &Kuri) -> Option<String> {
        let h = &kuri.hash;
        if h.len() < 4 || !is_safe_segment(book_uuid) {
            return None; // too short to shard / not a usable book id — a miss (mirrors LocalBackend)
        }
        Some(format!("{}/{}/{}/{}/{}/{}", self.base_url, book_uuid, kuri.scheme, &h[0..2], &h[2..4], h))
    }
}

impl Backend for RemoteBackend {
    fn resolve(&self, book_uuid: &str, kuri: &Kuri) -> Resolution {
        match self.url_for(book_uuid, kuri) {
            Some(url) => Resolution::Redirect(url),
            None => Resolution::Miss,
        }
    }

    /// A redirect holds no bytes here to measure, so this backend can only say WHETHER it answers —
    /// `Unknown` where it would redirect, `Miss` where it would miss. It deliberately does not go and
    /// ask the remote: a HEAD per object would reintroduce, inside the size phase, the per-object round
    /// trip the batch route exists to remove.
    fn size(&self, book_uuid: &str, kuri: &Kuri) -> SizeHint {
        match self.url_for(book_uuid, kuri) {
            Some(_) => SizeHint::Unknown,
            None => SizeHint::Miss,
        }
    }
}

/// The gateway: try backends in policy order; the first non-`Miss` wins. Local first (fast, sovereign),
/// then LAN, then GCS (redirect) — the bytes' physical location is invisible to the caller, and the
/// permalink never changes as content migrates between backends.
pub struct Gateway {
    backends: Vec<Box<dyn Backend>>,
}

impl Gateway {
    pub fn new(backends: Vec<Box<dyn Backend>>) -> Self {
        Gateway { backends }
    }

    pub fn resolve(&self, book_uuid: &str, kuri: &Kuri) -> Resolution {
        for backend in &self.backends {
            match backend.resolve(book_uuid, kuri) {
                Resolution::Miss => continue,
                hit => return hit,
            }
        }
        Resolution::Miss
    }

    /// `resolve`'s length, without `resolve`'s read — walked by the SAME chain rule (first backend that
    /// does not `Miss` wins), so `size` and `resolve` always agree about which backend answers.
    ///
    /// Written as the same `for`/`continue` loop rather than a `find_map` on purpose: `find_map` treats
    /// `Unknown` as "keep looking", which would consult a LATER backend than `resolve` would and hand
    /// back a length from a backend that is never asked for the bytes.
    pub fn size(&self, book_uuid: &str, kuri: &Kuri) -> SizeHint {
        for backend in &self.backends {
            match backend.size(book_uuid, kuri) {
                SizeHint::Miss => continue,
                hint => return hint,
            }
        }
        SizeHint::Miss
    }
}

/// The backend policy, assembled into a `Gateway` in chain order: the local store first (fast,
/// sovereign), then an optional LAN mount (a second local dir — an NFS/SMB mount of a network content
/// repo, served not redirected), then an optional remote base (a LAN HTTP repo or a GCS mirror, which
/// redirects). Keeping this here (not in `main`) makes the wiring unit-testable. A config with no
/// backends yields a gateway that misses everything — honest, not a panic.
#[derive(Debug, Default, Clone)]
pub struct GatewayConfig {
    /// The local content store root (the sharded layout the archiver writes). Served.
    pub store_root: Option<String>,
    /// A mounted LAN content repository (filesystem path). Served like the local store.
    pub lan_mount_root: Option<String>,
    /// A remote base URL (LAN HTTP repo or GCS mirror). Redirected.
    pub remote_base_url: Option<String>,
}

impl GatewayConfig {
    pub fn into_gateway(self) -> Gateway {
        let mut backends: Vec<Box<dyn Backend>> = Vec::new();
        if let Some(root) = self.store_root {
            backends.push(Box::new(LocalBackend::new(root)));
        }
        if let Some(root) = self.lan_mount_root {
            backends.push(Box::new(LocalBackend::new(root)));
        }
        if let Some(base) = self.remote_base_url {
            backends.push(Box::new(RemoteBackend::new(base)));
        }
        Gateway::new(backends)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    const BK: &str = "book-1"; // a book uuid for the tests (storage is per-book)

    fn kuri(prefix: &str) -> Kuri {
        Kuri::parse(&format!("blake3://{}", prefix.repeat(32))).unwrap()
    }

    fn write_blob(root: &Path, book: &str, k: &Kuri, bytes: &[u8]) {
        let dir = root.join(book).join(&k.scheme).join(&k.hash[0..2]).join(&k.hash[2..4]);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join(&k.hash), bytes).unwrap();
    }

    struct Stub(Resolution);
    impl Backend for Stub {
        fn resolve(&self, _book_uuid: &str, _kuri: &Kuri) -> Resolution {
            self.0.clone()
        }
    }

    /// A backend that answers `resolve` and `size` INDEPENDENTLY, so a test can construct the exact
    /// disagreement a wrong chain walk produces.
    struct Pair(Resolution, SizeHint);
    impl Backend for Pair {
        fn resolve(&self, _b: &str, _k: &Kuri) -> Resolution {
            self.0.clone()
        }
        fn size(&self, _b: &str, _k: &Kuri) -> SizeHint {
            self.1
        }
    }

    #[test]
    fn local_backend_states_a_length_without_reading_the_bytes() {
        let dir = tempdir().unwrap();
        let k = kuri("ab");
        write_blob(dir.path(), BK, &k, b"twelve bytes");
        let b = LocalBackend::new(dir.path());

        assert_eq!(b.size(BK, &k), SizeHint::Known(12));
        // and it agrees with what `resolve` would actually hand over — the invariant the batch route's
        // budget is decided from. A length that disagreed with the bytes would produce a frame whose
        // header promised one count and whose body carried another.
        match b.resolve(BK, &k) {
            Resolution::Serve(bytes) => assert_eq!(bytes.len(), 12),
            other => panic!("expected Serve, got {other:?}"),
        }
        // absent => Miss, in BOTH, because the batch route reads a `Miss` as "-1, nothing holds it"
        assert_eq!(b.size(BK, &kuri("cd")), SizeHint::Miss);
        assert_eq!(b.resolve(BK, &kuri("cd")), Resolution::Miss);
    }

    #[test]
    fn a_backend_that_does_not_implement_size_says_unknown_never_miss() {
        // The default matters more than it looks. `Unknown` costs the batch route a read; `Miss` would
        // make it report a HELD object absent. Every backend written before `size` existed inherits this
        // default, so the safe answer has to be the default one.
        let b = Stub(Resolution::Serve(vec![1, 2, 3]));
        assert_eq!(b.size(BK, &kuri("ab")), SizeHint::Unknown);
    }

    #[test]
    fn gateway_size_answers_from_the_same_backend_resolve_would() {
        let k = kuri("ab");

        // a MISS is walked past, exactly as `resolve` walks past it
        let g = Gateway::new(vec![
            Box::new(Pair(Resolution::Miss, SizeHint::Miss)),
            Box::new(Pair(Resolution::Serve(vec![0; 7]), SizeHint::Known(7))),
        ]);
        assert_eq!(g.size(BK, &k), SizeHint::Known(7));

        // an UNKNOWN is NOT walked past. This is the case a `find_map` gets wrong: it treats `Unknown`
        // as "keep looking" and returns a length from a backend `resolve` never reaches — here it would
        // report 7 bytes for an object the gateway answers with a redirect, so the batch route would
        // budget for bytes it is never going to hold.
        let g = Gateway::new(vec![
            Box::new(Pair(Resolution::Redirect("https://x/y".into()), SizeHint::Unknown)),
            Box::new(Pair(Resolution::Serve(vec![0; 7]), SizeHint::Known(7))),
        ]);
        assert_eq!(g.size(BK, &k), SizeHint::Unknown,
                   "size consulted a later backend than resolve would");
        assert!(matches!(g.resolve(BK, &k), Resolution::Redirect(_)), "control: resolve stops there");

        // nothing holds it
        let g = Gateway::new(vec![Box::new(Pair(Resolution::Miss, SizeHint::Miss))]);
        assert_eq!(g.size(BK, &k), SizeHint::Miss);
    }

    #[test]
    fn remote_backend_can_say_whether_it_answers_but_not_how_long() {
        // It redirects, so it holds no bytes here to measure — but it must still distinguish "I answer
        // for this" from "I don't", or the chain walk above cannot work.
        let r = RemoteBackend::new("https://mirror.example/base");
        assert_eq!(r.size(BK, &kuri("ab")), SizeHint::Unknown);
        // a hash too short to shard is a miss in `resolve`; `size` has to agree
        let short = Kuri::parse("blake3://abc").unwrap();
        assert_eq!(r.resolve(BK, &short), Resolution::Miss);
        assert_eq!(r.size(BK, &short), SizeHint::Miss);
    }

    #[test]
    fn refuses_a_book_that_would_escape_or_traverse() {
        // The book half of the same boundary. Both backends join it beside the hash, so it is the other
        // request-controlled string reaching a path. Harder to exploit than the hash was — the caller
        // needs a capability minted for the id — but the check costs one function, and a book-scoped
        // capability raises the stakes from one object to a whole book.
        let k = Kuri::parse("blake3://cafebabe").unwrap();
        let local = LocalBackend::new(std::path::Path::new("/store"));
        let remote = RemoteBackend::new("https://mirror.example/base");
        // BOTH join sites asserted. An earlier version named both backends in this comment and asserted
        // only `path_for` — so reverting the `url_for` guard passed all 74 tests, and that call site
        // could have been deleted with nothing to say so. `is_safe_segment(bad)` being false is a
        // property of the HELPER; it is not evidence that either caller consults it.
        for bad in ["", "..", ".", "../BK2", "a/b", "BK\\..", "/abs", "BK?x=1", "BK#frag", "BK x"] {
            assert!(!is_safe_segment(bad), "book {bad:?} passed the segment rule");
            assert!(local.path_for(bad, &k).is_none(), "book {bad:?} produced a path");
            assert!(remote.url_for(bad, &k).is_none(), "book {bad:?} produced a URL");
        }
        // positive control: the ids this estate actually uses must still resolve at BOTH sites, or this
        // is an outage rather than a fix
        for good in ["BK", "book-1", "feed-book", "5b12f7ba-dd6e-58a8-aa55-0fd4bd0d9e30"] {
            assert!(is_safe_segment(good), "book {good:?} was refused");
            assert!(local.path_for(good, &k).is_some(), "book {good:?} produced no path");
            assert!(remote.url_for(good, &k).is_some(), "book {good:?} produced no URL");
        }
    }

    #[test]
    fn refuses_a_hash_that_would_escape_the_store() {
        // The arbitrary-read exploit, pinned. `PathBuf::join` with an ABSOLUTE component discards
        // everything to its left, so an unconstrained hash reaching `path_for` reads any file the
        // process can. Latent while the kuri came only from the signed capability; reachable the moment
        // a caller could supply one.
        for bad in ["blake3:///etc/passwd", "blake3:///tmp/outside.txt"] {
            assert!(Kuri::parse(bad).is_err(), "{bad} parsed — the store can be escaped");
        }
    }

    #[test]
    fn refuses_a_hash_that_would_traverse_to_another_book() {
        // The cross-book exploit, pinned. The book comes from the capability, but `../` in the hash
        // walks out of this book's namespace and into another's — which is exactly what an earlier
        // comment on the serve route wrongly claimed could not happen.
        for bad in ["blake3://../../BK2/blake3/cd/cd/cdcd0000", "blake3://..%2f..%2fBK2", "blake3://a/b"] {
            assert!(Kuri::parse(bad).is_err(), "{bad} parsed — another book is reachable");
        }
    }

    #[test]
    fn refuses_a_non_hex_or_uppercase_hash_and_a_slashed_scheme() {
        for bad in [
            "blake3://NOTHEX",          // uppercase — the estate only ever emits lowercase hexdigest
            "blake3://zzzz",            // out of the hex alphabet
            "blake3://cafe babe",       // whitespace
            "blake3://*",               // the book-scope sentinel is not an object
            "a/b://cafe",               // a separator smuggled through the SCHEME half
            "BLAKE3://cafe",            // uppercase scheme
        ] {
            assert!(Kuri::parse(bad).is_err(), "{bad} parsed");
        }
    }

    #[test]
    fn still_parses_every_kuri_the_estate_actually_mints() {
        // The positive control for all three refusals above: the real thing must still work, or the
        // constraint is a denial of service rather than a fix.
        let real = content_address(b"some sealed bytes");
        let k = Kuri::parse(&real).expect("a freshly computed content address must parse");
        assert_eq!(k.scheme, "blake3");
        assert_eq!(format!("{}://{}", k.scheme, k.hash), real);
    }

    #[test]
    fn parses_scheme_and_hash() {
        let k = Kuri::parse("blake3://abcd1234").unwrap();
        assert_eq!(k.scheme, "blake3");
        assert_eq!(k.hash, "abcd1234");
    }

    #[test]
    fn rejects_bare_digest_or_empty_half() {
        assert!(Kuri::parse("abcd1234").is_err());
        assert!(Kuri::parse("blake3://").is_err());
        assert!(Kuri::parse("://x").is_err());
    }

    #[test]
    fn local_backend_serves_a_stored_blob() {
        let dir = tempdir().unwrap();
        let k = kuri("ab");
        write_blob(dir.path(), BK, &k, b"sealed bytes");
        assert_eq!(LocalBackend::new(dir.path()).resolve(BK, &k), Resolution::Serve(b"sealed bytes".to_vec()));
    }

    #[test]
    fn local_backend_namespaces_by_book() {
        // the SAME kuri under a DIFFERENT book is a miss — storage is per-book, blobs are isolated
        let dir = tempdir().unwrap();
        let k = kuri("ab");
        write_blob(dir.path(), BK, &k, b"book-1 bytes");
        let be = LocalBackend::new(dir.path());
        assert_eq!(be.resolve(BK, &k), Resolution::Serve(b"book-1 bytes".to_vec()));
        assert_eq!(be.resolve("other-book", &k), Resolution::Miss);
    }

    #[test]
    fn local_backend_misses_absent_blob() {
        let dir = tempdir().unwrap();
        assert_eq!(LocalBackend::new(dir.path()).resolve(BK, &kuri("cd")), Resolution::Miss);
    }

    #[test]
    fn content_address_matches_the_python_archiver() {
        // cross-language contract: these are content.store.blake3_kuri(...) computed in Python
        assert_eq!(content_address(b"sealed bytes"),
                   "blake3://5330de805185427a861a83f32d9f1c4437133c90d7afeb6a631ecda5f72a15fa");
        assert_eq!(content_address(b"pushed content"),
                   "blake3://eb06a2272e3f3935d334be66279d56fd962389a7536af67a4933d40bdea21b22");
    }

    #[test]
    fn store_then_serve_round_trips_and_is_idempotent() {
        let dir = tempdir().unwrap();
        let be = LocalBackend::new(dir.path());
        let bytes = b"pushed content";
        let k = Kuri::parse(&content_address(bytes)).unwrap();
        assert!(!be.has(BK, &k));
        assert_eq!(be.store(BK, &k, bytes).unwrap(), true); // newly written
        assert!(be.has(BK, &k));
        assert_eq!(be.store(BK, &k, bytes).unwrap(), false); // already present (idempotent)
        assert_eq!(be.resolve(BK, &k), Resolution::Serve(bytes.to_vec())); // serves what was pushed
        assert_eq!(be.resolve("other-book", &k), Resolution::Miss); // per-book isolation holds
    }

    #[test]
    fn gateway_first_hit_wins() {
        let gw = Gateway::new(vec![
            Box::new(Stub(Resolution::Serve(b"local".to_vec()))),
            Box::new(Stub(Resolution::Redirect("https://gcs/x".into()))),
        ]);
        assert_eq!(gw.resolve(BK, &kuri("11")), Resolution::Serve(b"local".to_vec()));
    }

    #[test]
    fn gateway_falls_through_miss_to_redirect() {
        // local misses → fall through to a redirect backend (e.g. GCS signed URL)
        let gw = Gateway::new(vec![
            Box::new(Stub(Resolution::Miss)),
            Box::new(Stub(Resolution::Redirect("https://signed.example/blob".into()))),
        ]);
        assert_eq!(gw.resolve(BK, &kuri("ef")), Resolution::Redirect("https://signed.example/blob".into()));
    }

    #[test]
    fn gateway_all_miss_is_miss() {
        let gw = Gateway::new(vec![Box::new(Stub(Resolution::Miss))]);
        assert_eq!(gw.resolve(BK, &kuri("22")), Resolution::Miss);
    }

    #[test]
    fn remote_backend_redirects_with_the_per_book_sharded_layout() {
        let k = kuri("ab"); // hash = "ab" * 32
        let r = RemoteBackend::new("https://storage.googleapis.com/mnem-mirror");
        assert_eq!(
            r.resolve(BK, &k),
            Resolution::Redirect(format!("https://storage.googleapis.com/mnem-mirror/{BK}/blake3/ab/ab/{}", k.hash))
        );
    }

    #[test]
    fn remote_backend_normalizes_trailing_slashes() {
        let k = kuri("cd");
        let r = RemoteBackend::new("http://nas.local:9000/");
        assert_eq!(
            r.resolve(BK, &k),
            Resolution::Redirect(format!("http://nas.local:9000/{BK}/blake3/cd/cd/{}", k.hash))
        );
    }

    #[test]
    fn remote_backend_short_hash_is_miss() {
        let short = Kuri::parse("blake3://ab").unwrap();
        assert_eq!(RemoteBackend::new("http://nas.local").resolve(BK, &short), Resolution::Miss);
    }

    #[test]
    fn config_local_then_remote_serves_local_else_redirects() {
        let dir = tempdir().unwrap();
        let held = kuri("11");
        write_blob(dir.path(), BK, &held, b"sovereign bytes");
        let gw = GatewayConfig {
            store_root: Some(dir.path().to_string_lossy().into_owned()),
            lan_mount_root: None,
            remote_base_url: Some("https://storage.googleapis.com/mnem-mirror".into()),
        }
        .into_gateway();
        // held locally -> served from the local store (sovereign first)
        assert_eq!(gw.resolve(BK, &held), Resolution::Serve(b"sovereign bytes".to_vec()));
        // not local -> falls through to the remote redirect (per-book path)
        let absent = kuri("22");
        assert_eq!(
            gw.resolve(BK, &absent),
            Resolution::Redirect(format!("https://storage.googleapis.com/mnem-mirror/{BK}/blake3/22/22/{}", absent.hash))
        );
    }

    #[test]
    fn config_lan_mount_serves_when_local_misses() {
        let local = tempdir().unwrap();
        let lan = tempdir().unwrap();
        let k = kuri("33");
        write_blob(lan.path(), BK, &k, b"from the LAN mount"); // only the LAN mount holds it
        let gw = GatewayConfig {
            store_root: Some(local.path().to_string_lossy().into_owned()),
            lan_mount_root: Some(lan.path().to_string_lossy().into_owned()),
            remote_base_url: None,
        }
        .into_gateway();
        assert_eq!(gw.resolve(BK, &k), Resolution::Serve(b"from the LAN mount".to_vec()));
    }

    #[test]
    fn empty_config_misses_everything() {
        assert_eq!(GatewayConfig::default().into_gateway().resolve(BK, &kuri("44")), Resolution::Miss);
    }

    #[test]
    fn store_reports_an_object_already_held_and_refuses_one_held_at_the_wrong_size() {
        let dir = tempdir().unwrap();
        let be = LocalBackend::new(dir.path());
        let bytes = b"durable";
        let k = Kuri::parse(&crate::content_address(bytes)).unwrap();
        assert!(be.store("BK", &k, bytes).unwrap(), "a fresh object is newly stored");
        assert!(!be.store("BK", &k, bytes).unwrap(), "an object already held is success, not a rewrite");
        // an interrupted write left a short object under the address: not the object, and not a silent pass
        let k2 = Kuri::parse(&crate::content_address(b"other object")).unwrap();
        let p = be.path_for("BK", &k2).unwrap();
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(&p, b"oth").unwrap();
        assert!(be.store("BK", &k2, b"other object").is_err(), "a short object was reported stored");
    }

    #[test]
    fn a_durable_root_the_read_chain_cannot_see_is_refused() {
        assert!(check_durable_root(None, "/tmp/store", None).is_ok());
        assert!(check_durable_root(Some("/mnt/content"), "/tmp/store", Some("/mnt/content")).is_ok());
        assert!(check_durable_root(Some("/tmp/store"), "/tmp/store", None).is_ok());
        assert!(check_durable_root(Some("/mnt/content"), "/tmp/store", None).is_err());
        assert!(check_durable_root(Some("/mnt/content"), "/tmp/store", Some("/mnt/other")).is_err());
    }

    #[test]
    fn accepts_go_to_the_durable_root_when_one_is_set() {
        assert_eq!(accept_root(Some("/mnt/content".into()), "/tmp/store".into()), "/mnt/content");
        assert_eq!(accept_root(None, "/tmp/store".into()), "/tmp/store");
        assert_eq!(accept_root(Some(String::new()), "/tmp/store".into()), "/tmp/store");
    }

    #[test]
    fn a_stream_mirror_that_overlaps_a_content_root_is_refused() {
        assert!(check_mirror_dir(None, &["/tmp/store"]).is_ok());
        assert!(check_mirror_dir(Some("/tmp/mirror"), &["/tmp/store", "/var/lib/mnem/content"]).is_ok());
        assert!(check_mirror_dir(Some("/var/lib/mnem/content/"), &["/var/lib/mnem/content"]).is_err());
        assert!(check_mirror_dir(Some("/var/lib/mnem/content/mirror"), &["/var/lib/mnem/content"]).is_err());
        assert!(check_mirror_dir(Some("/var/lib"), &["/var/lib/mnem/content"]).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn HELD_is_believed_only_once_the_object_it_found_is_synced() {
        // The retry after a failed gcsfuse upload finds the dirty local inode at full size (the #736 gate):
        // "held" must go through an fsync of what it found. An object it cannot even open is not held.
        use std::os::unix::fs::PermissionsExt;
        let dir = tempdir().unwrap();
        let be = LocalBackend::new(dir.path());
        let bytes = b"found in place";
        let k = Kuri::parse(&crate::content_address(bytes)).unwrap();
        let p = be.path_for("BK", &k).unwrap();
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(&p, bytes).unwrap();
        std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o000)).unwrap();
        let got = be.store("BK", &k, bytes);
        std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(got.is_err(), "an object found in place was reported held without being synced");
        assert!(!be.store("BK", &k, bytes).unwrap(), "a syncable object in place is held");
    }
}
