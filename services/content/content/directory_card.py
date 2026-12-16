"""The `live_stream_card` yType — the cross-book LIVE DIRECTORY for loops.mnem.com.

A stream is its own book, so "what's live right now?" cannot be answered by reading one book. This is the
aggregation surface: ONE card per stream book, filed into a shared **live-directory book**, so the public
site renders the "LIVE now" list from a single `walk()` — no fan-out across every stream book. It reuses the
SHAPE of `physical.directory.book_summary` (per-entity-sharded, superseded-in-place, pinned to
`as_of_root_kuri` for staleness) — the codebase's cross-book registry precedent.

Written by the SAME go-live / stop lifecycle that files the `stream_session` ledger: `announce_live` at
open, `announce_ended` at finalize. The directory-writer MUST verify the announcer is an actant of the
announced stream's channel before accepting a card (the book_summary `summarized_by` discipline) so nobody
can announce someone else's stream live — that chain check is the caller's (it needs a chain handle); this
module carries `announced_by` + `channel_id` for it to check.

TWO critic-driven correctness rules baked in here:

  * PHANTOM-LIVE (a crashed go-live never re-files `ended`, so status alone lies forever). A live card
    carries `heartbeat_at`, refreshed by the go-live push loop; `list_live` treats a card as live ONLY if
    it is status=live AND FRESH (heartbeat within a staleness window, or a caller-supplied liveness probe),
    and `sweep_phantoms` actively re-files stale cards to `ended` so the durable record self-heals.
  * NO PUBLIC-READ BOOK. The directory book stays operator-write / listener-read like any book; the public
    NEVER reads raw sealed yObjs. `directory_index_page` renders the cards to HTML server-side — the public
    gets a rendered projection (+ an optional viewer-count poll to a no-store endpoint), not the book.
"""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

from .inspect import read_record
from .navigate import NotInTree

LIVE_STREAM_CARD_YTYPE = "/ytypes/live_stream_card/"
_LIVE_CARD_UUID_NAMESPACE = UUID("c3d4e5f6-1a2b-4c3d-8e4f-5a6b7c8d9e0f")
DIRECTORY_PREFIX = "/directory/"
LIVE_STREAM_CARD_STATUSES = ("live", "ended")
# A stream's discovery visibility. `public` = listed on the public loops.mnem.com page (the default, EP-3).
# `unlisted` = NOT listed in the public directory, but WATCHABLE BY LINK — its cleartext HLS is still
# mirrored to the public plane so a link-holder can play it (list_live excludes it; the mirror serves it).
# `granted` = NOT listed AND NOT byte-public — only surfaced to an authorized listing, and its HLS is NOT
# mirrored to the public plane (byte-level privacy: sealed segments + key delivery to granted listeners).
LIVE_STREAM_CARD_VISIBILITY = ("public", "unlisted", "granted")
DEFAULT_STALE_AFTER_SECONDS = 30   # ~3× the 4s/10s segment cadence + slack; a fresh stream re-heartbeats well within


def card_path(book_uuid: str) -> str:
    """The card's sharded path — `/directory/<aa>/<bb>/<book_uuid>.yobj` (the inventory 2×2 UUID shard, one
    leaf per stream book, superseded in place). Many-writer high-churn directory → sharded so no single
    folder grows unbounded."""
    if not book_uuid or "/" in book_uuid or len(book_uuid) < 4:
        raise ValueError("book_uuid must be a uuid handle without '/'")
    return f"{DIRECTORY_PREFIX}{book_uuid[:2]}/{book_uuid[2:4]}/{book_uuid}.yobj"


def viewer_path_for(book_uuid: str, session_id: str) -> str:
    """The LOGICAL play path — the public site prepends MNEM_VIEWER_BASE (the CDN host). NO absolute URL in
    the yObj (the yettagam logical-only rule); mirrors ops/stream.py's viewer_url shape."""
    return f"/{book_uuid}/stream/{session_id}/live.m3u8"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


# ---- the book-local yType -------------------------------------------------------------------------

LIVE_STREAM_CARD_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "live_stream_card",
    "label": "Live Stream Card",
    "description": (
        "The cross-book LIVE DIRECTORY entry for loops.mnem.com — one per stream book in a shared "
        "live-directory book, so the public 'LIVE now' list is one walk(). Filed live at go-live, ended at "
        "stop, by the stream's actant (announced_by, verified an actant of channel_id — the book_summary "
        "discipline). heartbeat_at is refreshed while live; a reader treats a card as live only if fresh "
        "(status alone lies — a crashed stream stays 'live' forever). viewer_path is LOGICAL (the site "
        "prepends the CDN base). Book-local (no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "book_uuid": {"type": "string", "description": "The stream's own book uuid — ALSO this record's "
                                                           "uuid (one card per stream book, supersedes in place)."},
            "channel_id": {"type": "integer", "description": "The stream book's chain channel — an id, not a "
                                                             "URL. announced_by must be an actant of it."},
            "stream_id": {"type": "string", "description": "The stream's stable id (from its card)."},
            "title": {"type": "string", "description": "Display title for the directory row."},
            "status": {"type": "string", "x:enum": list(LIVE_STREAM_CARD_STATUSES),
                       "description": "live at open_session, ended at finalize (or when the freshness sweep "
                                      "expires a phantom). The public list filters status==live AND fresh."},
            "visibility": {"type": "string", "x:enum": list(LIVE_STREAM_CARD_VISIBILITY),
                           "description": "public (listed on loops.mnem.com — default) or granted (NOT publicly "
                                          "listed; only an authorized listing surfaces it). Absent = public."},
            "session_id": {"type": "string", "description": "Current/last session id — builds the viewer_path."},
            "viewer_path": {"type": "string", "description": "LOGICAL play path /<book>/stream/<sid>/live.m3u8; "
                                                             "the site prepends MNEM_VIEWER_BASE. Never a URL."},
            "started_at": {"type": "string", "description": "When this session went live (ISO …Z) — sort key + "
                                                            "'live for Nm'."},
            "heartbeat_at": {"type": "string", "description": "Last liveness beat (ISO …Z), refreshed by the "
                                                              "go-live push loop. Freshness = now - heartbeat_at "
                                                              "≤ the staleness window; the phantom-live guard."},
            "announced_by": {"type": "string", "description": "ss58 of the announcer (the operator actant that "
                                                              "writes on the streamer's behalf) — verify it is "
                                                              "an actant of channel_id before accepting."},
            "as_of_root_kuri": {"type": "string", "description": "The stream book's root_kuri at announce time "
                                                                 "— the staleness pin (book_summary discipline)."},
            "announced_at": {"type": "string", "description": "The caller's clock at announce (ISO …Z)."},
            "niche": {"type": "string", "description": "Optional facet copied from the stream card."},
            "tagline": {"type": "string", "description": "Optional facet copied from the stream card."},
            "owner_username": {"type": "string", "description": "Optional public streamer handle for "
                                                                "'streamed by @user' attribution."},
        },
        "required": ["book_uuid", "channel_id", "stream_id", "title", "status", "session_id",
                     "viewer_path", "started_at", "announced_by", "as_of_root_kuri", "announced_at"],
    },
}


def define_directory_type(dir_book: Any, *, key: bytes, signer: Any, file_arikuri: bool = True) -> str:
    """File the book-local live_stream_card type into the live-directory book's /.ytypes/ (once, at setup)."""
    from .book_local_types import define_local_type
    return define_local_type(dir_book, LIVE_STREAM_CARD_LOCAL_TYPE, key=key, signer=signer,
                             file_arikuri=file_arikuri)


def build_live_stream_card(book_uuid: str, channel_id: int, stream_id: str, title: str, *,
                           status: str, session_id: str, started_at: str, announced_by: str,
                           as_of_root_kuri: str, announced_at: Optional[str] = None,
                           heartbeat_at: Optional[str] = None, viewer_path: Optional[str] = None,
                           niche: Optional[str] = None, tagline: Optional[str] = None,
                           owner_username: Optional[str] = None, visibility: str = "public") -> dict:
    """Build a `/ytypes/live_stream_card/` yObj. uuid is deterministic in book_uuid so a re-announce (live →
    heartbeat → ended) supersedes the same leaf. `viewer_path` defaults from (book_uuid, session_id).
    `visibility` public (default; listed on loops.mnem.com) or granted (not publicly listed)."""
    if status not in LIVE_STREAM_CARD_STATUSES:
        raise ValueError(f"status={status!r} not in {LIVE_STREAM_CARD_STATUSES}")
    if visibility not in LIVE_STREAM_CARD_VISIBILITY:
        raise ValueError(f"visibility={visibility!r} not in {LIVE_STREAM_CARD_VISIBILITY}")
    for f, v in (("book_uuid", book_uuid), ("stream_id", stream_id), ("title", title),
                 ("session_id", session_id), ("started_at", started_at), ("announced_by", announced_by),
                 ("as_of_root_kuri", as_of_root_kuri)):
        if not v:
            raise ValueError(f"{f} is required")
    yobj: dict = {
        "ytype": LIVE_STREAM_CARD_YTYPE, "ytype_label": "Live Stream Card",
        "name": f"live-{stream_id}",
        "label": f"{title} ({status})",
        "description": f"live directory card for stream {stream_id} [{status}]",
        "uuid": str(uuid5(_LIVE_CARD_UUID_NAMESPACE, book_uuid)),
        "book_uuid": book_uuid, "channel_id": int(channel_id), "stream_id": stream_id, "title": title,
        "status": status, "session_id": session_id,
        "viewer_path": viewer_path or viewer_path_for(book_uuid, session_id),
        "started_at": started_at, "announced_by": announced_by, "as_of_root_kuri": as_of_root_kuri,
        "announced_at": announced_at or _now_iso(),
        "heartbeat_at": heartbeat_at or announced_at or _now_iso(),
        "visibility": visibility,
        "graph": [],
    }
    for k, v in (("niche", niche), ("tagline", tagline), ("owner_username", owner_username)):
        if v:
            yobj[k] = v
    return yobj


def _ensure_type(dir_book: Any, *, key: bytes, signer: Any) -> None:
    """Register-or-UPGRADE the book-local live_stream_card type on every write. A FRESH directory book has no
    `/.ytypes/live_stream_card/`, so `_file_card`'s strict/require_schema validate would 500 ('no schema for
    ytype') — the same deployed-artifact-drift trap the accounts + stream books close via their own ensure.
    define_local_type supersedes-in-place (identical content → no root churn), so this is idempotent.

    VERSION-AWARE, not if-absent-only (D1 / gate F1 on #422): the old `try resolve / except NotInTree` meant
    a directory book that already held the type NEVER learned a new property, so bumping
    `LIVE_STREAM_CARD_LOCAL_TYPE`'s `$version` did nothing and `_file_card`'s strict validation (against THAT
    book's own copy) still rejected the first card carrying it. `local_type_state` now decides: file it when
    absent, UPGRADE it when the book's copy is older, and hand off untouched when the book is current, is
    AHEAD of this build, or differs in MAJOR (non-additive — an explicit migration's job)."""
    from .book_local_types import (TYPE_AHEAD, TYPE_CURRENT, TYPE_MAJOR_MISMATCH, define_local_type,
                                   local_type_state)
    if local_type_state(dir_book, LIVE_STREAM_CARD_LOCAL_TYPE, key=key) in (
            TYPE_CURRENT, TYPE_AHEAD, TYPE_MAJOR_MISMATCH):
        return
    define_local_type(dir_book, LIVE_STREAM_CARD_LOCAL_TYPE, key=key, signer=signer, file_arikuri=False)


def _file_card(dir_book: Any, card: dict, *, key: bytes, signer: Any, file_arikuri: bool) -> str:
    from .book_local_types import book_local_resolver
    from .schema import validate_yobj
    _ensure_type(dir_book, key=key, signer=signer)
    validate_yobj(card, strict=True, require_schema=True, load=book_local_resolver(dir_book, key=key))
    return dir_book.file(card_path(card["book_uuid"]),
                         json.dumps(card, sort_keys=True, separators=(",", ":")).encode(),
                         key=key, signer=signer, ytype=LIVE_STREAM_CARD_YTYPE, file_arikuri=file_arikuri)


def announce_live(dir_book: Any, *, book_uuid: str, channel_id: int, stream_id: str, title: str,
                  session_id: str, started_at: str, announced_by: str, as_of_root_kuri: str,
                  key: bytes, signer: Any, niche: Optional[str] = None, tagline: Optional[str] = None,
                  owner_username: Optional[str] = None, visibility: str = "public",
                  file_arikuri: bool = True) -> str:
    """File (or refresh) the stream's directory card as `live`. Called at go-live. `visibility` public
    (listed on loops.mnem.com) or granted (not publicly listed). Returns the leaf kuri."""
    card = build_live_stream_card(book_uuid, channel_id, stream_id, title, status="live",
                                  session_id=session_id, started_at=started_at, announced_by=announced_by,
                                  as_of_root_kuri=as_of_root_kuri, niche=niche, tagline=tagline,
                                  owner_username=owner_username, visibility=visibility)
    return _file_card(dir_book, card, key=key, signer=signer, file_arikuri=file_arikuri)


def heartbeat(dir_book: Any, book_uuid: str, *, key: bytes, signer: Any, now: Optional[str] = None,
              file_arikuri: bool = True) -> Optional[str]:
    """Refresh a live card's `heartbeat_at` (the go-live push loop calls this periodically). Re-files the
    same leaf with an updated beat; no-op (None) if the card isn't present or already ended."""
    try:
        card = read_record(dir_book, card_path(book_uuid), key=key)
    except NotInTree:
        return None
    if card.get("status") != "live":
        return None
    card["heartbeat_at"] = now or _now_iso()
    return _file_card(dir_book, card, key=key, signer=signer, file_arikuri=file_arikuri)


def announce_ended(dir_book: Any, book_uuid: str, *, key: bytes, signer: Any,
                   file_arikuri: bool = True) -> Optional[str]:
    """Mark the stream's card `ended` (called at finalize). Re-files the SAME leaf (tombstone in the trail).
    Returns the new kuri, or None if no card was ever filed."""
    try:
        card = read_record(dir_book, card_path(book_uuid), key=key)
    except NotInTree:
        return None
    card["status"] = "ended"
    card["label"] = f"{card.get('title')} (ended)"
    return _file_card(dir_book, card, key=key, signer=signer, file_arikuri=file_arikuri)


def _is_fresh(card: dict, *, now: datetime, stale_after_seconds: int) -> bool:
    """A live card is fresh iff its last beat (heartbeat_at, else started_at/announced_at) is within the
    staleness window. This is the phantom-live guard — status=live alone is NOT trusted."""
    beat = _parse_iso(card.get("heartbeat_at") or card.get("started_at") or card.get("announced_at"))
    if beat is None:
        return False
    return (now - beat).total_seconds() <= stale_after_seconds


def list_live(dir_book: Any, *, key: bytes, now: Optional[str] = None,
              stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
              probe: Optional[Callable[[dict], bool]] = None, include_granted: bool = False) -> list:
    """The 'LIVE now' list: walk the directory book, keep cards that are status=live AND fresh. Freshness =
    `probe(card)` if given (e.g. a live.json check), else the heartbeat window. Never trusts status alone
    (the phantom-live guard). By default returns ONLY `public` streams — `granted` streams are excluded
    from the public listing (`directory_index_page` calls this default). Pass `include_granted=True` for an
    AUTHORIZED listing (the caller must have established the viewer's right to see them). Newest-first."""
    now_dt = _parse_iso(now) or datetime.now(timezone.utc)
    out = []
    for path, _kuri in dir_book.walk():
        if not (path.startswith(DIRECTORY_PREFIX) and path.endswith(".yobj")):
            continue
        card = read_record(dir_book, path, key=key)
        if card.get("status") != "live":
            continue
        if not include_granted and card.get("visibility", "public") != "public":
            continue  # a granted stream is never in the PUBLIC listing
        fresh = probe(card) if probe is not None else _is_fresh(card, now=now_dt,
                                                                stale_after_seconds=stale_after_seconds)
        if fresh:
            out.append(card)
    out.sort(key=lambda c: c.get("started_at") or "", reverse=True)
    return out


def sweep_phantoms(dir_book: Any, *, key: bytes, signer: Any, now: Optional[str] = None,
                   stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
                   probe: Optional[Callable[[dict], bool]] = None, file_arikuri: bool = True) -> list:
    """Actively heal the durable record: re-file every STALE live card as `ended` (a crashed go-live never
    called finalize). Returns the list of book_uuids swept. Run lazily on read or on a periodic sweep — the
    directory would otherwise accumulate zombie 'live' cards (critic gap #4)."""
    now_dt = _parse_iso(now) or datetime.now(timezone.utc)
    swept = []
    for path, _kuri in dir_book.walk():
        if not (path.startswith(DIRECTORY_PREFIX) and path.endswith(".yobj")):
            continue
        card = read_record(dir_book, path, key=key)
        if card.get("status") != "live":
            continue
        fresh = probe(card) if probe is not None else _is_fresh(card, now=now_dt,
                                                                stale_after_seconds=stale_after_seconds)
        if not fresh:
            announce_ended(dir_book, card["book_uuid"], key=key, signer=signer, file_arikuri=file_arikuri)
            swept.append(card["book_uuid"])
    return swept


# ---- the rendered public projection (NOT a public-read book) --------------------------------------

def directory_index_page(cards: list, *, viewer_base: str, title: str = "loops — what's on now") -> str:
    """Render the public 'LIVE now' listing to a self-contained HTML page (the rendered PROJECTION — the
    public gets HTML, never the sealed directory book; critic gap #8). Each row links to
    `viewer_base + viewer_path` and polls `viewer_base + /<book>/stream/<sid>/viewers` (a no-store endpoint
    that bypasses the CDN — the only reliable live-count signal; critic gap #3) to show a live viewer count,
    gracefully showing nothing if the counter endpoint isn't there yet."""
    base = viewer_base.rstrip("/")
    esc = lambda s: html.escape(str(s or ""), quote=True)   # defense-in-depth: escape EVERY interpolation,
    safe_title = esc(title)                                 # text AND attribute context (', ", &, <, >)
    rows = []
    for c in cards:
        t = esc(c.get("title") or c.get("stream_id") or "untitled")
        who = esc(c.get("owner_username"))
        by = f'<span class="by">@{who}</span>' if who else ""
        watch = esc(base + (c.get("viewer_path") or ""))
        vbase = esc(base + "/" + (c.get("book_uuid") or "") + "/stream/" + (c.get("session_id") or ""))
        rows.append(
            f'<a class="row" href="{watch}"><span class="dot"></span>'
            f'<span class="t">{t}</span>{by}'
            f'<span class="vc" data-viewers="{vbase}/viewers"></span></a>')
    body = "\n".join(rows) if rows else '<div class="empty">nobody is live right now</div>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
  html,body{{margin:0;background:#0b0b0d;color:#e8e8ea;font:15px/1.6 system-ui,sans-serif}}
  .wrap{{max-width:720px;margin:0 auto;padding:1.2rem}}
  h1{{font-size:1.3rem;display:flex;align-items:center;gap:.5rem}}
  .live-dot{{width:.6rem;height:.6rem;border-radius:50%;background:#e0245e;box-shadow:0 0 .5rem #e0245e}}
  .row{{display:flex;align-items:center;gap:.6rem;padding:.8rem 1rem;margin:.5rem 0;border-radius:.6rem;
        background:#161619;color:inherit;text-decoration:none}}
  .row:hover{{background:#1e1e22}}
  .dot{{width:.5rem;height:.5rem;border-radius:50%;background:#e0245e;flex:none}}
  .t{{font-weight:600;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
  .by{{opacity:.6;font-size:.85rem}}
  .vc{{opacity:.7;font-size:.85rem;min-width:2.5rem;text-align:right}}
  .empty{{opacity:.5;padding:3rem;text-align:center}}
</style></head>
<body><div class="wrap">
  <h1><span class="live-dot"></span>{safe_title}</h1>
  <div id="list">{body}</div>
</div>
<script>
// Poll the per-stream no-store /viewers endpoint (bypasses the CDN — the only reliable live signal).
// Gracefully render nothing if the counter isn't deployed yet.
async function tick(){{
  for (const el of document.querySelectorAll('.vc[data-viewers]')) {{
    try {{
      const r = await fetch(el.dataset.viewers, {{cache:'no-store'}});
      if (r.ok) {{ const j = await r.json(); el.textContent = (j.count>0? '👁 '+j.count : ''); }}
    }} catch (e) {{ /* counter not up yet — leave blank */ }}
  }}
}}
tick(); setInterval(tick, 4000);
</script>
</body></html>
"""
