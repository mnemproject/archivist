"""stream — LIVE screen streaming as a mnembook. This module is the streaming ENGINE. The content layer only: like `content.timeline` / `content.publisher` it drives an
already-provisioned book and never touches infrastructure (capture, the media-server gateway, GCS,
Cloudflare all live outside this module).

The model — why it fits the sealed world without breaking it:

1. **HLS segments ARE content-addressed kuris.** Each immutable `.ts` segment is `blake3://…` of its
   own bytes — the exact shape the content store already speaks. The live path pushes those segments
   through the media-server gateway to a public GCS mirror; this module never sees segment bytes, only
   their kuris.
2. **The `.m3u8` playlist is a mutable PROJECTION** (runtime state — "LIVE lives in the instance, not
   the book"), served/mirrored live, finalized with `#EXT-X-ENDLIST` at stop. It is NOT a yObj.
3. **The `stream_session` yObj is the durable, honest ledger.** Filed at go-live with
   `status="live"` (so a record exists even if the app dies mid-stream), re-filed at stop with
   `status="ended"` + the ordered segment manifest `[{seq, duration, kuri, path}]` — the whole
   session reconstructable from the yObj + the content store. yObjs carry LOGICAL paths + kuris only,
   never GCS/CDN URLs (the yettagam hard rule); the physical URLs live only in the `.m3u8` projection.

Structure (all yObjs through the one validate gate; the custom types are BOOK-LOCAL `/.ytypes/`):

    /stream/card.yobj                                  stream — the streamer's directory card
    /streams/<YYYY-MM>/<DD>/<session-id>/
        stream_session.yobj                            stream_session — one per session (YFF-3 shard)

Going live is an explicit egress ACT under **EP-3 `live-stream`** (the policy registered in
`content.publisher.EGRESS_POLICIES`): everything captured between go-live and stop is public, by
prior declaration — one honest record per session, never per segment. The session-id is
`<started_at-compact>-<short-uuid>` so lexical order ≈ time order AND the shard path is derivable
from the id alone (the timeline TID lesson) — finalize needs nothing but the id.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4, uuid5

from . import publisher
from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .navigate import NotInTree
from .schema import validate_yobj

CARD_PATH = "/stream/card.yobj"
STREAMS_PREFIX = "/streams/"
CARD_YTYPE = "/ytypes/stream/"
SESSION_YTYPE = "/ytypes/stream_session/"
LIVE_STREAM_POLICY = "EP-3"
_UUID_NS = UUID("b7e14d02-9a63-4c58-8f21-3d05e7a1c964")
# A session id is `<YYYYMMDDTHHMMSSZ>-<8 hex>` — the shard path is derived by slicing YYYYMMDD off the
# front, so the id MUST match this shape or the shard would be garbage (a foot-gun for a custom id).
_SID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")

_CARD_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "stream", "label": "Stream",
    "description": "Book-local: the streamer's directory card — the stable identity of a stream "
                   "(title, blurb, niche) that the platform directory lists. One per stream book.",
    "kind": "concrete", "final": False, "singleton": True, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"stream_id": {"type": "string"}, "title": {"type": "string"},
                              "niche": {"type": "string"}, "tagline": {"type": "string"}},
               "required": ["stream_id", "title"]},
}

_SESSION_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "stream_session", "label": "Stream Session",
    "description": "Book-local: one live session — user-asserted started_at, status live|ended, the "
                   "applied EP egress policy, and the ordered segment manifest (seq, duration, kuri, "
                   "logical path). The honest ledger of what went public; the .m3u8 is a projection "
                   "of this, not stored here.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"stream_id": {"type": "string"}, "title": {"type": "string"},
                              "status": {"type": "string"},
                              "started_at": {"type": "string"}, "ended_at": {"type": "string"},
                              "duration_seconds": {"type": "number"},
                              "stream_format": {"type": "string"},
                              "resolution": {"type": "object"},
                              "bitrate_kbps": {"type": "integer"},
                              "policy": {"type": "string"},
                              "segment_count": {"type": "integer"},
                              "segments": {"type": "array"}},
               "required": ["status", "started_at", "policy"]},
}


def _iso(when: Any) -> str:
    """Normalize a datetime or ISO string to a UTC `…Z` second-precision string (the stored + compared
    form — string order == time order). Mirrors timeline._iso."""
    if isinstance(when, str):
        when = datetime.fromisoformat(when.replace("Z", "+00:00"))
    if not isinstance(when, datetime):
        raise ValueError(f"time must be a datetime or ISO string, got {type(when).__name__}")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _check_policy(policy: str) -> None:
    """The egress vocab wall (the publisher lesson): a stream's policy must be a registered EP-n."""
    if policy not in publisher.EGRESS_POLICIES:
        raise ValueError(f"policy={policy!r} not in {publisher.EGRESS_POLICIES}")


def _ensure_types(book: Any, *, key: bytes, signer: Any) -> None:
    for doc in (_CARD_TYPE_DOC, _SESSION_TYPE_DOC):
        try:
            book.resolve(local_type_path(doc["name"]))
        except NotInTree:
            define_local_type(book, doc, key=key, signer=signer)


def _file_yobj(book: Any, path: str, yobj: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base ⊕ book-local type) then seal + file — the timeline/project convention."""
    validate_yobj(yobj, require_schema=True, load=book_local_resolver(book, key=key))
    return book.file(path, json.dumps(yobj).encode("utf-8"), key=key, signer=signer, ytype=yobj["ytype"])


def _require_valid_sid(session_id: str) -> str:
    """A session id must be the canonical `<YYYYMMDDTHHMMSSZ>-<8 hex>` shape, because the shard path is
    derived by slicing the date off its front — an arbitrary id would produce a garbage/empty shard."""
    if not _SID_RE.match(session_id or ""):
        raise ValueError(f"session_id {session_id!r} is not a valid <YYYYMMDDTHHMMSSZ>-<hex> id")
    return session_id


def _session_base(session_id: str) -> str:
    """The shard path for a session, derived from its id alone (YFF-3 date shard). The id starts
    `YYYYMMDDT…` so `YYYY-MM/DD` is a pure function of it — finalize needs no extra state."""
    d = _require_valid_sid(session_id)[:8]                    # YYYYMMDD
    return f"{STREAMS_PREFIX}{d[:4]}-{d[4:6]}/{d[6:8]}/{session_id}"


def _session_path(session_id: str) -> str:
    return f"{_session_base(session_id)}/stream_session.yobj"


def new_session_id(started_at: Any) -> str:
    """`<started_at-compact>-<short-uuid>` — lexical order ≈ time order; the shard is derivable from it."""
    return f"{_dt(_iso(started_at)):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"


# --- the streamer's card ---------------------------------------------------------------------------

def set_card(book: Any, *, stream_id: str, title: str, description: Optional[str] = None,
             niche: Optional[str] = None, tagline: Optional[str] = None,
             key: bytes, signer: Any) -> dict:
    """Create/replace the stream's directory card. Idempotent — filing at the fixed CARD_PATH
    overwrites the singleton."""
    _ensure_types(book, key=key, signer=signer)
    card = {
        "ytype": CARD_YTYPE, "ytype_label": "Stream",
        "name": stream_id, "label": title,
        "description": description or f"the {stream_id} stream",
        "uuid": str(uuid5(_UUID_NS, f"stream:{stream_id}")),
        "graph": [], "stream_id": stream_id, "title": title,
        **({"niche": niche} if niche else {}),
        **({"tagline": tagline} if tagline else {}),
    }
    _file_yobj(book, CARD_PATH, card, key=key, signer=signer)
    return card


def read_card(book: Any, *, key: bytes) -> dict:
    try:
        return read_record(book, CARD_PATH, key=key)
    except NotInTree:
        raise ValueError("book has no stream card; call set_card first") from None


# --- a live session --------------------------------------------------------------------------------

def _session_yobj(book: Any, *, session_id: str, stream_id: str, title: Optional[str],
                  started_at: str, status: str, policy: str, ended_at: Optional[str] = None,
                  segments: Optional[list] = None, resolution: Optional[dict] = None,
                  bitrate_kbps: Optional[int] = None) -> dict:
    yobj = {
        "ytype": SESSION_YTYPE, "ytype_label": "Stream Session",
        "name": session_id, "label": title or session_id,
        "description": f"stream session {session_id} ({status})",
        "uuid": str(uuid5(_UUID_NS, f"stream_session:{getattr(book, 'book_uuid', 'book')}:{session_id}")),
        "graph": [], "stream_id": stream_id,
        "status": status, "started_at": started_at, "stream_format": "hls", "policy": policy,
    }
    if title:
        yobj["title"] = title
    if ended_at:
        yobj["ended_at"] = ended_at
        yobj["duration_seconds"] = max(0.0, (_dt(ended_at) - _dt(started_at)).total_seconds())
    if resolution:
        yobj["resolution"] = resolution
    if bitrate_kbps is not None:
        yobj["bitrate_kbps"] = int(bitrate_kbps)
    if segments is not None:
        yobj["segments"] = segments
        yobj["segment_count"] = len(segments)
    return yobj


def open_session(book: Any, *, started_at: Any = None, title: Optional[str] = None,
                 policy: str = LIVE_STREAM_POLICY, resolution: Optional[dict] = None,
                 bitrate_kbps: Optional[int] = None, session_id: Optional[str] = None,
                 key: bytes, signer: Any) -> dict:
    """Go live — the explicit egress ACT (run only after operator confirmation). Files the
    `stream_session` record with `status="live"` so an honest ledger entry exists from the first
    moment, even if the stream never cleanly stops. Returns
    `{session_id, path, started_at, session}`."""
    _check_policy(policy)
    stream_id = read_card(book, key=key)["stream_id"]         # a session belongs to a carded stream
    _ensure_types(book, key=key, signer=signer)
    started_iso = _iso(started_at) if started_at is not None else _iso(datetime.now(timezone.utc))
    sid = _require_valid_sid(session_id) if session_id else new_session_id(started_iso)
    yobj = _session_yobj(book, session_id=sid, stream_id=stream_id, title=title,
                         started_at=started_iso, status="live", policy=policy,
                         resolution=resolution, bitrate_kbps=bitrate_kbps)
    _file_yobj(book, _session_path(sid), yobj, key=key, signer=signer)
    return {"session_id": sid, "path": _session_path(sid), "started_at": started_iso,
            "session": yobj, "root_kuri": book.root_kuri}


def finalize_session(book: Any, session_id: str, *, segments: list, ended_at: Any = None,
                     title: Optional[str] = None, resolution: Optional[dict] = None,
                     bitrate_kbps: Optional[int] = None, policy: str = LIVE_STREAM_POLICY,
                     key: bytes, signer: Any) -> dict:
    """Stop — re-file the session at the same path with `status="ended"`, the ordered segment
    manifest, and the computed duration. This is the immutable posterity record; the same call is the
    crash-recovery "finalize last session" path. `segments`: `[{seq, duration, kuri, path}]`
    (kuris + logical paths only). The started_at is recovered from the open record so a caller that
    only kept the id can still finalize."""
    _check_policy(policy)
    path = _session_path(session_id)
    try:
        prior = read_record(book, path, key=key)
    except NotInTree:
        raise ValueError(f"no open session {session_id!r} to finalize") from None
    if prior.get("status") == "ended":
        # the ended record is the immutable posterity truth — don't let a stale re-run rewrite it
        raise ValueError(f"session {session_id!r} is already ended; refusing to re-finalize")
    started_iso = prior["started_at"]
    ended_iso = _iso(ended_at) if ended_at is not None else _iso(datetime.now(timezone.utc))
    yobj = _session_yobj(book, session_id=session_id,
                         stream_id=prior.get("stream_id") or read_card(book, key=key)["stream_id"],
                         title=title or prior.get("title"),
                         started_at=started_iso, status="ended", policy=policy, ended_at=ended_iso,
                         segments=list(segments),
                         resolution=resolution or prior.get("resolution"),
                         bitrate_kbps=bitrate_kbps if bitrate_kbps is not None
                         else prior.get("bitrate_kbps"))
    _file_yobj(book, path, yobj, key=key, signer=signer)
    return {"session_id": session_id, "path": path, "session": yobj, "root_kuri": book.root_kuri}


def append_live_segments(book: Any, session_id: str, *, new_segments: list, key: bytes, signer: Any) -> dict:
    """Extend a LIVE session's ordered segment manifest (status stays `live`) — the batched growth a streaming
    runtime commits + pushes each cadence (the ANCHORED manifest is the viewer gate, so a segment is watchable
    only once it lands here + is anchored). Re-files the same
    session path with the appended segments. Refuses if the session is already `ended` (posterity is
    immutable — finalize is terminal). Returns `{session_id, segments, session, root_kuri}`."""
    path = _session_path(session_id)
    try:
        prior = read_record(book, path, key=key)
    except NotInTree:
        raise ValueError(f"no open session {session_id!r} to append to") from None
    if prior.get("status") == "ended":
        raise ValueError(f"session {session_id!r} is ended; cannot append to an immutable record")
    segments = list(prior.get("segments") or []) + list(new_segments)
    yobj = _session_yobj(book, session_id=session_id,
                         stream_id=prior.get("stream_id") or read_card(book, key=key)["stream_id"],
                         title=prior.get("title"), started_at=prior["started_at"], status="live",
                         policy=prior.get("policy", LIVE_STREAM_POLICY), segments=segments,
                         resolution=prior.get("resolution"), bitrate_kbps=prior.get("bitrate_kbps"))
    _file_yobj(book, path, yobj, key=key, signer=signer)
    return {"session_id": session_id, "segments": segments, "session": yobj, "root_kuri": book.root_kuri}


def read_sessions(book: Any, *, key: bytes, newest_first: bool = True) -> list:
    """All sessions, ordered by `started_at` (the asserted time, not the filing order)."""
    out = [read_record(book, path, key=key)
           for path, _kuri in book.walk()
           if path.startswith(STREAMS_PREFIX) and path.endswith("/stream_session.yobj")]
    out.sort(key=lambda s: (s.get("started_at") or "", s.get("name") or ""), reverse=newest_first)
    return out


def get_session(book: Any, session_id: str, *, key: bytes) -> dict:
    try:
        return read_record(book, _session_path(session_id), key=key)
    except NotInTree:
        raise KeyError(f"stream session {session_id!r} not found") from None


# --- the remote-streamer ingest filer (the `stream` write lane) ------------------------------------

def stream_filer(book: Any, items: list, params: dict, *, key: bytes, signer: Any,
                 file_arikuri: bool = True, by: Optional[str] = None) -> dict:
    """File ONE `stream_session` from a spooled ingest envelope — how a REMOTE streamer (a book-level API
    participant carrying the `stream` scope, NO chain seat) records a session on their OWN stream book over
    HTTP (`POST /books/{book}/ingest`, filer='stream'). One item, application/json, the stream_session
    fields. The walls, at drain time (the `mail_filer` discipline — never trust a client-shaped yObj):
    - the record is REBUILT server-side via `_session_yobj` from an explicit allow-list of fields, so the
      `ytype`, `uuid`, `name` and structure are OURS, not the client's (no type-confusion, no injected
      extras) — the client contributes only its own session content (segments, timings, title);
    - the path is DERIVED from `session_id` (the canonical `<YYYYMMDDT…>-<hex>` shape) — a client can't
      forge a path outside its own date-shard;
    - `status` is gated to `live|ended`, `policy` to a registered EP-n, and the rebuilt yObj is
      `strict`-validated against the book-local resolver (rejects anything off-schema);
    - CROSS-BOOK spoofing is already impossible: the `stream`-scoped api key is scoped to `(book_uuid,
      key_id)` at the edge (`index.repository.get_api_participant`), so a key can only ever deposit into
      the ONE book it was minted for — a streamer cannot reach another account's book via this lane.
    The HLS BYTES do NOT ride this lane — they take the media-server cap-gated PUT; this is the durable
    ledger record only."""
    if len(items) != 1:
        raise ValueError("stream filer: exactly one item (the stream_session fields as JSON)")
    if items[0].get("mime_type") != "application/json":
        raise ValueError("stream filer: the item must be application/json")
    fields = json.loads(items[0]["data"])
    sid = _require_valid_sid(fields.get("session_id") or fields.get("name") or "")
    status = fields.get("status")
    if status not in ("live", "ended"):
        raise ValueError(f"stream_session status {status!r} must be live|ended")
    if not fields.get("started_at"):
        raise ValueError("stream filer: started_at is required")
    policy = fields.get("policy") or LIVE_STREAM_POLICY
    _check_policy(policy)
    _ensure_types(book, key=key, signer=signer)
    # REBUILD server-side (mail_filer discipline): our ytype/uuid/structure, the client's own content only.
    yobj = _session_yobj(book, session_id=sid, stream_id=fields.get("stream_id") or read_card(book, key=key)["stream_id"],
                         title=fields.get("title"), started_at=fields["started_at"], status=status,
                         policy=policy, ended_at=fields.get("ended_at"), segments=fields.get("segments"),
                         resolution=fields.get("resolution"), bitrate_kbps=fields.get("bitrate_kbps"))
    validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    path = _session_path(sid)
    kuri = book.file(path, json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
                     key=key, signer=signer, ytype=SESSION_YTYPE, file_arikuri=file_arikuri)
    return {"path": path, "kuri": kuri, "session_id": sid, "root_kuri": book.root_kuri}


def register_stream_filer() -> None:
    """Register `stream` in the generic ingest FILERS registry (idempotent) — the drain's closed-vocab
    wall. Mirrors `mail.register_mail_filer`; called by the ingress wire-ups."""
    from content import inbox
    inbox.FILERS["stream"] = stream_filer


# --- the viewer page (web watch) -------------------------------------------------------------------

def viewer_page(playlist_url: str, *, title: str = "loops") -> str:
    """A minimal, self-contained watch page for a playlist URL: native HLS on Safari/iOS, hls.js
    elsewhere. Live plays at the live edge; once the playlist gains #EXT-X-ENDLIST it is a scrubbable
    VOD at the same URL. Served from stream.<apex> (Cloudflare→GCS) or the media server in dev; one
    file, no build step."""
    safe_title = title.replace("<", "&lt;").replace(">", "&gt;")
    url_js = json.dumps(playlist_url)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
  html,body{{margin:0;height:100%;background:#0b0b0d;color:#e8e8ea;font:15px/1.5 system-ui,sans-serif}}
  .wrap{{display:flex;flex-direction:column;height:100%}}
  header{{padding:.6rem 1rem;display:flex;align-items:center;gap:.6rem}}
  .dot{{width:.6rem;height:.6rem;border-radius:50%;background:#e0245e;box-shadow:0 0 .5rem #e0245e}}
  video{{flex:1;width:100%;background:#000;min-height:0}}
  .msg{{padding:2rem;text-align:center;opacity:.7}}
</style></head>
<body><div class="wrap">
  <header><span class="dot"></span><strong>{safe_title}</strong><span id="state" class="msg" style="padding:0"></span><span id="vc" style="margin-left:auto;opacity:.8;font-size:.9rem"></span></header>
  <video id="v" controls autoplay playsinline></video>
  <div id="off" class="msg" hidden>stream offline</div>
</div>
<script>
const URL_ = {url_js}, v = document.getElementById("v");
function native(){{ return v.canPlayType("application/vnd.apple.mpegurl") !== ""; }}
function play(){{
  if (native()) {{ v.src = URL_; return; }}
  const s = document.createElement("script");
  s.src = "https://cdn.jsdelivr.net/npm/hls.js@1/dist/hls.min.js";
  s.onload = () => {{
    if (!window.Hls || !Hls.isSupported()) {{ v.src = URL_; return; }}
    const hls = new Hls({{ liveSyncDurationCount: 3, lowLatencyMode: false }});
    hls.loadSource(URL_); hls.attachMedia(v);
  }};
  s.onerror = () => {{ v.src = URL_; }};
  document.head.appendChild(s);
}}
play();
// Poll-as-heartbeat viewer count: a per-page nonce, a `no-store` GET (bypasses the CDN → reaches origin;
// the playlist GET can't, it's cached). This page counts itself as one viewer and shows the live number.
const VURL = URL_.replace(/\\/live\\.m3u8.*$/, "/viewers");
const C = Math.random().toString(36).slice(2) + Date.now().toString(36);
const vc = document.getElementById("vc");
async function beat(){{
  try {{
    const r = await fetch(VURL + "?hb=1&c=" + C, {{ cache: "no-store" }});
    if (r.ok) {{ const j = await r.json(); vc.textContent = j.count > 0 ? ("👁 " + j.count) : ""; }}
  }} catch (e) {{ /* counter not up yet */ }}
}}
beat(); setInterval(beat, 4000);
</script>
</body></html>
"""
