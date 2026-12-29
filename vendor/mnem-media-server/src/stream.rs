//! Live HLS streaming surface (PLAT-2 / mnem stream) — the gateway BECOMES the stream server.
//!
//! An HLS stream is just content the gateway already speaks: each `.ts` segment is immutable bytes,
//! so its blake3 kuri IS its address (dual-homed into the sovereign local store, exactly like the
//! push-accept route). The one mutable part is the `.m3u8` playlist — a projection re-authored as
//! segments append. Both land in a **public mirror** the streamer writes (cap-gated) and anonymous
//! viewers read (no cap: a live stream is public by prior declaration — the EP-3 egress act).
//!
//! **Fan-out stays cheap and out of the gateway's pipe.** In production the mirror dir is a
//! gcsfuse-mounted bucket fronted by Cloudflare (cache rules by extension: `.ts` immutable/forever,
//! `.m3u8`/`live.json` near-zero TTL), so viewers hit the CDN, not `:8066`. The gateway's own public
//! GET serves the same bytes for local dev and as the origin — it never has to hold GCS credentials
//! (transport stays with the deployment, the same principle as `RemoteBackend` / the index's signed
//! URLs). Content-type + cache intent are declared here (`meta_for`) so a dir→bucket sync can apply
//! them as object metadata where the CDN doesn't derive them from the extension.

use std::collections::HashMap;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// The freshness window for the concurrent-viewer gauge — a client counts as present if it heartbeat
/// within this window. The watch page polls every ~4s, so ~3× that gives slack for a missed beat.
pub const VIEWER_WINDOW: Duration = Duration::from_secs(12);

/// What a served (or mirrored) stream object should say about itself.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ObjectMeta {
    pub content_type: &'static str,
    /// The `Cache-Control` a CDN/browser should apply — the whole cheap-fan-out story in one header.
    pub cache_control: &'static str,
}

/// The cache/type policy for a stream object, by extension. Segments never change under their name
/// (each is content-addressed) → cache forever, immutable. The playlist + the live pointer change
/// every few seconds → near-zero TTL so a watcher always re-reads the live edge.
pub fn meta_for(name: &str) -> ObjectMeta {
    if name.ends_with(".ts") {
        ObjectMeta { content_type: "video/mp2t", cache_control: "public, max-age=31536000, immutable" }
    } else if name.ends_with(".m3u8") {
        ObjectMeta { content_type: "application/vnd.apple.mpegurl", cache_control: "public, max-age=2" }
    } else if name.ends_with(".json") {
        ObjectMeta { content_type: "application/json", cache_control: "public, max-age=1" }
    } else if name.ends_with(".m4s") || name.ends_with(".mp4") {
        ObjectMeta { content_type: "video/mp4", cache_control: "public, max-age=31536000, immutable" }
    } else {
        ObjectMeta { content_type: "application/octet-stream", cache_control: "no-store" }
    }
}

/// A relative object path is SAFE to join under the mirror root: non-empty, no absolute anchor, and
/// every component is a plain name (no `.`/`..`, no separators smuggled in). The write is cap-gated
/// and the read is public, so both go through this — a stream URL can never escape its book prefix.
pub fn is_safe_rel(rel: &str) -> bool {
    if rel.is_empty() || rel.starts_with('/') || rel.starts_with('\\') {
        return false;
    }
    rel.split('/').all(|seg| !seg.is_empty() && seg != "." && seg != ".." && !seg.contains('\\'))
}

/// Where a stream's PUBLIC objects live: playlists, segments, the `live.json` pointer. Written by the
/// streamer (cap-gated) and read by anyone (the public mirror). One impl now — a local directory
/// (which in production is a gcsfuse-mounted bucket) — kept behind a trait so a native GCS/S3 writer
/// can drop in without touching the HTTP layer.
pub trait StreamMirror: Send + Sync {
    /// Write `bytes` at book-relative `rel` (e.g. `<sid>/seg-00001.ts`, `<sid>/live.m3u8`,
    /// `live.json`). Overwrites — the playlist and pointer are meant to be re-authored. `rel` is
    /// pre-validated by `is_safe_rel`.
    fn put(&self, book_uuid: &str, rel: &str, bytes: &[u8]) -> io::Result<()>;
    /// Read the object at book-relative `rel`, or `None` if absent.
    fn get(&self, book_uuid: &str, rel: &str) -> Option<Vec<u8>>;
}

/// A stream mirror backed by a local directory: bytes at `<root>/<bookUUID>/<rel>`. In production
/// `root` is a mounted bucket (gcsfuse) fronted by Cloudflare; in dev it's a tempdir and the
/// gateway's own GET serves it. Per-book namespacing mirrors the content store.
pub struct LocalDirMirror {
    root: PathBuf,
}

impl LocalDirMirror {
    pub fn new(root: impl AsRef<Path>) -> Self {
        LocalDirMirror { root: root.as_ref().to_path_buf() }
    }

    fn path_for(&self, book_uuid: &str, rel: &str) -> Option<PathBuf> {
        if book_uuid.is_empty() || book_uuid.contains('/') || book_uuid == ".." || !is_safe_rel(rel) {
            return None;
        }
        Some(self.root.join(book_uuid).join(rel))
    }
}

impl StreamMirror for LocalDirMirror {
    fn put(&self, book_uuid: &str, rel: &str, bytes: &[u8]) -> io::Result<()> {
        let path = self
            .path_for(book_uuid, rel)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "unsafe stream path"))?;
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&path, bytes)
    }

    fn get(&self, book_uuid: &str, rel: &str) -> Option<Vec<u8>> {
        self.path_for(book_uuid, rel).and_then(|p| fs::read(p).ok())
    }
}

/// Concurrent-viewer gauge (PLAT-2 / Live). In-memory, per (book, session). **Poll-as-heartbeat**: the
/// watch page GETs `/:book/stream/<sid>/viewers?hb=1&c=<nonce>` every few seconds — a `no-store`
/// response, so it bypasses the CDN and actually reaches origin (the playlist GET can't: it's cached at
/// `max-age=2`, so origin would see ~1 hit regardless of audience). Each distinct `c` (one nonce per open
/// watch page) seen within `VIEWER_WINDOW` is one viewer; the listing page reads the count WITHOUT a
/// heartbeat. Honest limitation: single-process + client-supplied nonce — a multi-instance/edge
/// deployment needs edge counting for a true number; this is the origin gauge, not a security control.
#[derive(Default)]
pub struct ViewerTracker {
    seen: Mutex<HashMap<(String, String), HashMap<String, Instant>>>,
}

/// Bounds on what the gauge keeps in memory: streams at once, and viewers of one stream.
const MAX_SESSIONS: usize = 100;
const MAX_CLIENTS: usize = 10_000;
/// Names the watch page makes are far shorter; a longer one is somebody filling memory, and is not counted.
const MAX_NAME: usize = 96;

impl ViewerTracker {
    pub fn new() -> Self {
        Self::default()
    }

    /// Record a heartbeat from client `c` on (book, sid), prune stale clients, return the fresh count.
    pub fn heartbeat(&self, book: &str, sid: &str, c: &str, window: Duration) -> usize {
        if book.len() > MAX_NAME || sid.len() > MAX_NAME || c.len() > MAX_NAME {
            return self.count(book, sid, window);
        }
        let now = Instant::now();
        let mut map = self.seen.lock().unwrap();
        let key = (book.to_string(), sid.to_string());
        // Anyone may beat, with any names they like, so what is kept is bounded: a full map first drops every
        // session nobody watches any more, and what still does not fit is not counted.
        if !map.contains_key(&key) && map.len() >= MAX_SESSIONS {
            map.retain(|_, clients| {
                clients.retain(|_, t| now.duration_since(*t) <= window);
                !clients.is_empty()
            });
            if map.len() >= MAX_SESSIONS {
                return 0;
            }
        }
        let inner = map.entry(key).or_default();
        inner.retain(|_, t| now.duration_since(*t) <= window);
        if inner.len() < MAX_CLIENTS || inner.contains_key(c) {
            inner.insert(c.to_string(), now);
        }
        inner.len()
    }

    /// The current fresh count for (book, sid) WITHOUT recording anything (the listing page reads).
    pub fn count(&self, book: &str, sid: &str, window: Duration) -> usize {
        let now = Instant::now();
        let mut map = self.seen.lock().unwrap();
        match map.get_mut(&(book.to_string(), sid.to_string())) {
            Some(inner) => {
                inner.retain(|_, t| now.duration_since(*t) <= window);
                inner.len()
            }
            None => 0,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn the_gauge_keeps_a_bounded_number_of_sessions_and_forgets_the_quiet_ones() {
        let t = ViewerTracker::new();
        let hour = Duration::from_secs(3600);
        for i in 0..MAX_SESSIONS {
            assert_eq!(t.heartbeat("BK", &format!("s{i}"), "c", hour), 1);
        }
        assert_eq!(t.heartbeat("BK", "one-more", "c", hour), 0);
        assert_eq!(t.heartbeat("BK", "s0", &"n".repeat(MAX_NAME + 1), hour), 1); // an overlong name is not kept
        assert_eq!(t.heartbeat("BK", "s0", "d", hour), 2); // one already there still counts
        assert_eq!(t.seen.lock().unwrap().len(), MAX_SESSIONS);
        std::thread::sleep(Duration::from_millis(5));
        assert_eq!(t.heartbeat("BK", "one-more", "c", Duration::from_millis(1)), 1); // the quiet ones made room
        assert_eq!(t.seen.lock().unwrap().len(), 1);
    }

    #[test]
    fn one_session_counts_a_bounded_number_of_viewers() {
        let t = ViewerTracker::new();
        let hour = Duration::from_secs(3600);
        for i in 0..MAX_CLIENTS + 5 {
            t.heartbeat("BK", "s", &format!("c{i}"), hour);
        }
        assert_eq!(t.count("BK", "s", hour), MAX_CLIENTS);
    }

    #[test]
    fn meta_by_extension() {
        assert_eq!(meta_for("seg-00001.ts").content_type, "video/mp2t");
        assert!(meta_for("seg-00001.ts").cache_control.contains("immutable"));
        assert_eq!(meta_for("live.m3u8").content_type, "application/vnd.apple.mpegurl");
        assert_eq!(meta_for("live.m3u8").cache_control, "public, max-age=2");
        assert_eq!(meta_for("live.json").content_type, "application/json");
        assert_eq!(meta_for("mystery").content_type, "application/octet-stream");
    }

    #[test]
    fn rejects_traversal_and_absolute_paths() {
        assert!(is_safe_rel("sid/seg-00001.ts"));
        assert!(is_safe_rel("live.json"));
        assert!(!is_safe_rel(""));
        assert!(!is_safe_rel("/etc/passwd"));
        assert!(!is_safe_rel("../secret"));
        assert!(!is_safe_rel("sid/../../secret"));
        assert!(!is_safe_rel("sid//seg.ts")); // empty component
    }

    #[test]
    fn put_then_get_round_trips_per_book() {
        let dir = tempdir().unwrap();
        let m = LocalDirMirror::new(dir.path());
        m.put("BK", "s1/seg-00001.ts", b"segment bytes").unwrap();
        assert_eq!(m.get("BK", "s1/seg-00001.ts"), Some(b"segment bytes".to_vec()));
        assert_eq!(m.get("OTHER", "s1/seg-00001.ts"), None); // per-book isolation
        assert_eq!(m.get("BK", "s1/missing.ts"), None);
    }

    #[test]
    fn put_overwrites_the_playlist() {
        let dir = tempdir().unwrap();
        let m = LocalDirMirror::new(dir.path());
        m.put("BK", "s1/live.m3u8", b"#EXTM3U\n#v1").unwrap();
        m.put("BK", "s1/live.m3u8", b"#EXTM3U\n#v2").unwrap(); // re-authored
        assert_eq!(m.get("BK", "s1/live.m3u8"), Some(b"#EXTM3U\n#v2".to_vec()));
    }

    #[test]
    fn unsafe_paths_are_refused_on_write() {
        let dir = tempdir().unwrap();
        let m = LocalDirMirror::new(dir.path());
        assert!(m.put("BK", "../escape", b"x").is_err());
        assert!(m.put("..", "s1/seg.ts", b"x").is_err());
    }

    #[test]
    fn viewer_tracker_counts_distinct_clients() {
        let vt = ViewerTracker::new();
        let w = Duration::from_secs(60);
        assert_eq!(vt.count("BK", "s1", w), 0); // nobody yet
        assert_eq!(vt.heartbeat("BK", "s1", "a", w), 1);
        assert_eq!(vt.heartbeat("BK", "s1", "b", w), 2); // a distinct client
        assert_eq!(vt.heartbeat("BK", "s1", "a", w), 2); // same client re-beats — not double-counted
        assert_eq!(vt.count("BK", "s1", w), 2); // read without heartbeating
        assert_eq!(vt.count("BK", "s2", w), 0); // per-session isolation
        // a zero window makes every prior beat stale → pruned to 0
        assert_eq!(vt.count("BK", "s1", Duration::from_secs(0)), 0);
    }
}
