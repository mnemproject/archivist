//! mnem-media-server binary: serve the content gateway on the canonical permalink port (8066).
//! Config from env: MS_CAPABILITY_KEY (hex, shared with the index), MS_PORT (or Cloud Run's PORT),
//! MS_BIND (bind host; default 127.0.0.1, set 0.0.0.0 in a container), and the backend chain
//! (local → LAN mount → remote): MS_STORE_ROOT (local content store, default ./store),
//! MS_LAN_ROOT (optional mounted LAN content repo), MS_REMOTE_BASE (optional LAN HTTP repo / GCS
//! mirror base — redirected), and MS_STREAM_MIRROR_DIR (optional PLAT-2 live-stream public mirror —
//! a local dir, or in production a gcsfuse-mounted bucket fronted by Cloudflare).
//!
//! MS_DURABLE_ROOT (optional): where the accept routes WRITE — in production the content bucket mounted
//! read-write, on a laptop any directory (the store directory itself will do). UNSET, THE ACCEPT ROUTES
//! REFUSE (503): MS_STORE_ROOT is `/tmp` on a Cloud Run tenant, and a write kept there is lost on recycle. It must also be
//! one of the roots reads are served from (MS_STORE_ROOT or MS_LAN_ROOT), or an accepted object could not
//! be read back through this server: the process refuses to start on that misconfiguration.

use std::sync::Arc;

use mnem_media_server::capability::CapabilityVerifier;
use mnem_media_server::http::{build_router, now_unix, AppState};
use mnem_media_server::stream::{LocalDirMirror, StreamMirror, ViewerTracker};
use mnem_media_server::{accept_root, check_durable_root, check_mirror_dir, GatewayConfig, LocalBackend};

fn hex_decode(s: &str) -> Vec<u8> {
    (0..s.len()).step_by(2).filter_map(|i| u8::from_str_radix(&s[i..i + 2], 16).ok()).collect()
}

#[tokio::main]
async fn main() {
    let key = hex_decode(&std::env::var("MS_CAPABILITY_KEY").expect("MS_CAPABILITY_KEY (hex) required"));
    // Port: MS_PORT, else Cloud Run's injected PORT, else the canonical 8066.
    let port: u16 = std::env::var("MS_PORT").ok()
        .or_else(|| std::env::var("PORT").ok())
        .and_then(|p| p.parse().ok())
        .unwrap_or(8066);
    // Bind host: 127.0.0.1 by default (local/sovereign); a container (Cloud Run) sets MS_BIND=0.0.0.0.
    let bind: std::net::IpAddr = std::env::var("MS_BIND").ok()
        .and_then(|h| h.parse().ok())
        .unwrap_or_else(|| std::net::IpAddr::from([127, 0, 0, 1]));

    let store_root = std::env::var("MS_STORE_ROOT").unwrap_or_else(|_| "./store".to_string());
    let lan_root = std::env::var("MS_LAN_ROOT").ok();
    let durable_root = std::env::var("MS_DURABLE_ROOT").ok().filter(|d| !d.is_empty());
    if let Err(why) = check_durable_root(durable_root.as_deref(), &store_root, lan_root.as_deref()) {
        eprintln!("mnem-media-server: {why} — refusing to start");
        std::process::exit(2);
    }
    let mirror_dir = std::env::var("MS_STREAM_MIRROR_DIR").ok().filter(|d| !d.is_empty()); // empty: streams off
    let mut content_roots: Vec<&str> = vec![store_root.as_str()];
    content_roots.extend(lan_root.as_deref());
    content_roots.extend(durable_root.as_deref());
    if let Err(why) = check_mirror_dir(mirror_dir.as_deref(), &content_roots) {
        eprintln!("mnem-media-server: {why} — refusing to start");
        std::process::exit(2);
    }
    let gateway = GatewayConfig {
        store_root: Some(store_root.clone()),
        lan_mount_root: lan_root,
        remote_base_url: std::env::var("MS_REMOTE_BASE").ok(),
    }
    .into_gateway();

    // PLAT-2 live streaming: the public mirror dir (in production a gcsfuse-mounted bucket fronted by
    // Cloudflare). Absent → this node is an ordinary content gateway and the /stream routes 503.
    let mirror: Option<Box<dyn StreamMirror>> = mirror_dir
        .map(|dir| Box::new(LocalDirMirror::new(dir)) as Box<dyn StreamMirror>);

    let state = AppState {
        gateway,
        verifier: CapabilityVerifier::new(key),
        now: now_unix,
        // accept pushes into the durable root when one is set, else the local store the gateway serves from
        store: Some(LocalBackend::new(accept_root(durable_root.clone(), store_root.clone()))),
        mirror,
        viewers: ViewerTracker::new(),
        durable: durable_root.is_some(),
    };
    let listener = tokio::net::TcpListener::bind((bind, port)).await.expect("bind");
    eprintln!("mnem-media-server: serving on http://{bind}:{port}");
    axum::serve(listener, build_router(Arc::new(state))).await.expect("serve");
}
