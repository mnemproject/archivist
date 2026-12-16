#!/usr/bin/env python3
"""Stream CLI (PLAT-2, loops) — run a live screen stream headless, no desktop app needed.

The operator flow over `content.stream` + the media-server stream namespace (docs/loops-design.md):
a stream is its OWN book; going live is an explicit egress ACT (EP-3). This CLI is the headless "wire
kit" — it proves the whole pipe (capture → push → mirror → viewer) so the desktop app is just a face
over the same protocol:

  ops/stream.py provision --book-uuid B --channel N --stream-id kuri-sessions --title "kuri sessions" \
      [--niche coding] [--tagline "watch me build mnem"]
  ops/stream.py go-live   --book-uuid B --channel N [--title "build the ingest"] \
      [--capture-device 1] [--fps 10] [--width 1920] [--bitrate 2500]
  ops/stream.py status    --book-uuid B --channel N
  ops/stream.py sessions  --book-uuid B --channel N [--limit 10]
  ops/stream.py url       --book-uuid B --channel N [--session <id>]

`go-live` runs in the FOREGROUND until Ctrl-C (SIGINT): on stop it finalizes the playlist (ENDLIST),
finalizes the `stream_session` yObj with the ordered segment manifest, and flips `live.json` to ended
— so the same viewer URL becomes an instant, scrubbable VOD.

Env: MNEM_MEDIA_BASE (the media server / stream.<apex>, e.g. http://127.0.0.1:8066),
MNEM_MS_CAPABILITY_FILE (a self-served token file from ops/request-capability.py — the SECURE streamer
path: the custodian minted + sealed it to you, the deployment master key never touched your box),
or MNEM_MS_CAPABILITY_KEY (hex, the SHARED deployment capability key to mint a token locally — custodian/
dev only; a streamer should not hold this),
MNEM_VIEWER_BASE (optional public viewer origin for printed URLs; defaults to MNEM_MEDIA_BASE), plus
the deployment stack env for the book (mirrors ops/timeline.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX,
MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB. Needs ffmpeg on PATH for go-live.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))


# --- pure helpers (unit-tested; no ffmpeg / no network) --------------------------------------------

def hls_playlist(segments: list, *, target_duration: int = 4, ended: bool = False,
                 key_line: "str | None" = None) -> str:
    """Author an EVENT HLS playlist from an ordered segment list `[{seq, duration}, …]`. EVENT (not a
    sliding window) so a late viewer scrubs back to the start — the right default for coding sessions.
    `ended` appends `#EXT-X-ENDLIST`, turning the live playlist into a finished VOD at the same URL.
    `key_line` (a `#EXT-X-KEY:METHOD=AES-128,…` from `content.hls_crypto.ext_x_key_line`) is inserted for a
    PRIVATE/granted stream whose segments are AES-128 encrypted — a public stream passes None (plaintext).

    TARGETDURATION is `ceil(max EXTINF)` (never below the nominal `target_duration`): the HLS spec
    (RFC 8216 §4.3.3.1) requires it to be >= every segment's rounded duration, and keyframe alignment
    routinely nudges a 4s segment just over 4.0s — a hardcoded 4 would make strict players reject it."""
    import math
    longest = max((float(s["duration"]) for s in segments), default=float(target_duration))
    target = max(int(target_duration), math.ceil(longest))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{target}",
             "#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-MEDIA-SEQUENCE:0"]
    if key_line:
        lines.append(key_line)   # applies to all following segments — they are AES-128 ciphertext
    for s in segments:
        lines.append(f"#EXTINF:{float(s['duration']):.3f},")
        lines.append(f"seg-{int(s['seq']):05d}.ts")
    if ended:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def segment_files(session_dir: str) -> list:
    """The ffmpeg-written segments in `session_dir`, in sequence order: `[(seq, path), …]`."""
    out = []
    for name in os.listdir(session_dir):
        if name.startswith("seg-") and name.endswith(".ts"):
            try:
                out.append((int(name[4:-3]), os.path.join(session_dir, name)))
            except ValueError:
                continue
    out.sort()
    return out


def parse_local_durations(local_m3u8: str) -> dict:
    """Map segment sequence → duration by reading ffmpeg's own local playlist (its `#EXTINF` lines
    precede each `seg-NNNNN.ts`). Absent/unreadable → empty; callers fall back to the target duration."""
    durations: dict = {}
    try:
        with open(local_m3u8, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return durations
    pending = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            try:
                pending = float(line[len("#EXTINF:"):].split(",", 1)[0])
            except ValueError:
                pending = None
        elif line.startswith("seg-") and line.endswith(".ts"):
            try:
                seq = int(line[4:-3])
            except ValueError:
                continue
            if pending is not None:
                durations[seq] = pending
            pending = None
    return durations


def ffmpeg_command(session_dir: str, *, capture_device: int, fps: int, width: int,
                   bitrate_kbps: int) -> list:
    """The v1 capture command: avfoundation screen input → H.264 (tuned for coding-session
    legibility: text over motion) → 4s HLS segments written to `session_dir`. The uploader authors
    the REAL playlist; `local.m3u8` here is only ffmpeg's own record (we read it for durations)."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-f", "avfoundation", "-capture_cursor", "1", "-framerate", str(fps),
        "-i", f"{capture_device}:none",
        "-vf", f"scale={width}:-2",
        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main", "-pix_fmt", "yuv420p",
        "-b:v", f"{bitrate_kbps}k", "-maxrate", f"{bitrate_kbps}k", "-bufsize", f"{bitrate_kbps * 2}k",
        "-g", str(fps * 4), "-keyint_min", str(fps * 4),
        "-force_key_frames", "expr:gte(t,n_forced*4)", "-an",
        "-f", "hls", "-hls_time", "4", "-hls_list_size", "0", "-hls_playlist_type", "event",
        "-hls_flags", "temp_file",
        "-hls_segment_filename", os.path.join(session_dir, "seg-%05d.ts"),
        os.path.join(session_dir, "local.m3u8"),
    ]


# --- the push client (media-server stream namespace) -----------------------------------------------

class PushClient:
    """PUTs stream objects to the media server's stream namespace, cap-gated for the book. The
    capability's kuri is a placeholder — the stream write path authorizes by BOOK (content-addressing
    self-validates the bytes), so one capability covers a whole session."""

    def __init__(self, media_base: str, book_uuid: str, capability: str):
        self.base = media_base.rstrip("/")
        self.book = book_uuid
        self.cap = capability

    def _put(self, rel: str, body: bytes, content_type: str) -> str:
        url = f"{self.base}/{self.book}/stream/{rel}"
        req = urllib.request.Request(url, data=body, method="PUT",
                                     headers={"x-mnem-capability": self.cap,
                                              "content-type": content_type})
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 — deployment-controlled URL
            return resp.read().decode("utf-8", "replace").strip()

    def put_segment(self, sid: str, seq: int, body: bytes) -> str:
        """PUT a segment; returns its blake3 kuri (the media server content-addresses it)."""
        return self._put(f"{sid}/seg-{seq:05d}.ts", body, "video/mp2t")

    def put_playlist(self, sid: str, text: str) -> None:
        self._put(f"{sid}/live.m3u8", text.encode("utf-8"), "application/vnd.apple.mpegurl")

    def put_live_json(self, obj: dict) -> None:
        self._put("live.json", json.dumps(obj).encode("utf-8"), "application/json")


# --- URLs ------------------------------------------------------------------------------------------

def viewer_url(viewer_base: str, book_uuid: str, sid: str) -> str:
    return f"{viewer_base.rstrip('/')}/{book_uuid}/stream/{sid}/live.m3u8"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- commands --------------------------------------------------------------------------------------

def _rebase_to_chain_root(stack, book) -> None:
    """Load the book's tree to the CURRENT on-chain root BEFORE filing + anchoring, so the anchor's CAS
    base is the live chain root — never a stale/empty local projection that would orphan the intervening
    writes (the lost-write class ops/ingest.py guards against, PR #77). No-op without a stack (unit tests
    pass a fake book)."""
    if stack is None:
        return
    root = stack.mnembook.channel_custodian_metadata(book.channel_id)
    if root and root != getattr(book, "root_kuri", None):
        book.load(root)


def _anchor_write(stack, book, signer, refile) -> None:
    """FILE (via `refile`) + ANCHOR + VERIFY — so a stream card / stream_session is REACHABLE FROM THE
    CHAIN, not merely filed into the store. The bug this closes: `provision`/`go-live` filed the yObj via
    `book.file` but never anchored, so `channel_custodian_metadata` stayed None — the "durable posterity
    record" (and the card that a later `go-live` on another machine must read) was stranded off-chain.

    `refile()` applies the write onto the book's CURRENT tree and returns the anchor's `documents` list;
    it runs through `Stack.anchor_with_rebase`, which PINS the CAS base to the root it rebased to and —
    when another writer lands mid-write — reloads the fresh root and RE-APPLIES `refile` on top (bounded),
    so both writes survive: never a silent clobber, never a stale-base loss. Without a stack (unit tests)
    the write is applied locally, once, and nothing is anchored."""
    if stack is None:
        refile()                                   # unit-test path: file locally only
        return
    res = stack.anchor_with_rebase(book.book_uuid, book.channel_id, signer=signer,
                                   committed_at=_now_iso(), refile=refile)
    if not getattr(res, "landed", False):
        why = ("another writer kept anchoring first (halted after retries)"
               if getattr(res, "halted", False) else "CAS lost")
        raise SystemExit(f"anchor FAILED on {book.book_uuid} — {why}; the write is NOT on-chain")
    chain_root = stack.mnembook.channel_custodian_metadata(book.channel_id)
    if chain_root != book.root_kuri:
        raise SystemExit(f"post-anchor verify FAILED: chain root {chain_root!r} != book root "
                         f"{book.root_kuri!r} — the write did not land durably")


def cmd_provision(book, key, signer, args, stack=None) -> int:
    from content import stream
    _rebase_to_chain_root(stack, book)      # file the card onto the LIVE root, then anchor it on-chain
    card = {}

    def refile():                           # re-appliable: anchor_with_rebase re-runs it on a fresh root
        existed = book.has_path(stream.CARD_PATH) if hasattr(book, "has_path") else False
        card.clear()
        card.update(stream.set_card(book, stream_id=args.stream_id, title=args.title,
                                    description=args.description, niche=args.niche,
                                    tagline=args.tagline, key=key, signer=signer))
        return [{"path": stream.CARD_PATH, "change": "modified" if existed else "added"}]

    _anchor_write(stack, book, signer, refile)
    where = "filed + anchored" if stack is not None else "filed"
    print(f"stream card {where} on {book.book_uuid}: {card['stream_id']} — {card['title']}",
          file=sys.stderr)
    print(json.dumps(card, indent=2))
    return 0


def cmd_go_live(book, key, signer, args, stack=None) -> int:  # pragma: no cover — ffmpeg + live network loop
    import shutil
    import signal
    import tempfile

    from content import stream

    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg not found on PATH — required for go-live")
    media_base = os.environ.get("MNEM_MEDIA_BASE") or "http://127.0.0.1:8066"
    cap = _mint_capability(book.book_uuid)
    viewer_base = os.environ.get("MNEM_VIEWER_BASE") or media_base

    resolution = {"width": args.width}          # height is auto-derived (scale=W:-2); don't assert 0
    started = _now_iso()
    _rebase_to_chain_root(stack, book)       # open ON the live root (loads the card `provision` anchored)
    opened = {}

    def _refile_open():                      # re-appliable: same started_at → the same session record
        opened.clear()
        opened.update(stream.open_session(book, started_at=started, title=args.title,
                                          resolution=resolution, bitrate_kbps=args.bitrate,
                                          key=key, signer=signer))
        return [{"path": opened["path"], "change": "added"}]

    _anchor_write(stack, book, signer, _refile_open)   # ledger entry on-chain NOW
    sid = opened["session_id"]
    # PRIVATE stream: encrypt each segment (AES-128, HLS #EXT-X-KEY) so only GRANTED listeners can watch.
    # The key is DERIVED from the book content key + sid — a granted listener already holds the content key
    # (via the read grant) so it derives the same key client-side; no separate key delivery. The #EXT-X-KEY
    # URI is a client-local handle the browser key-loader intercepts (it never fetches a real endpoint).
    private = getattr(args, "private", False)
    hls_key = key_line = None
    if private:
        from content import hls_crypto
        hls_key = hls_crypto.hls_key_from_content_key(key, sid)
        key_line = hls_crypto.ext_x_key_line(f"mnem-hls://{book.book_uuid}/{sid}")
        print("  · PRIVATE: segments AES-128 encrypted; only granted listeners (who hold the book key) can watch",
              file=sys.stderr)
    push = PushClient(media_base, book.book_uuid, cap)
    push.put_live_json({"status": "live", "session": sid, "started_at": started})
    # Announce LIVE in the shared directory (best-effort — a directory failure never breaks the stream).
    _dir = _open_directory()
    if _dir:
        try:
            _card = stream.read_card(book, key=key)
        except Exception:  # noqa: BLE001
            _card = {}
        _dir_announce_live(_dir, book, _card, sid, started, args.title, signer,
                           visibility="granted" if getattr(args, "private", False) else "public")
    url = viewer_url(viewer_base, book.book_uuid, sid)
    print(f"\n  ● LIVE — {url}\n    (this makes your screen public until you stop; Ctrl-C to end)\n",
          file=sys.stderr)

    session_dir = tempfile.mkdtemp(prefix=f"mnem-tv-{sid}-")
    local_m3u8 = os.path.join(session_dir, "local.m3u8")
    proc = subprocess.Popen(ffmpeg_command(session_dir, capture_device=args.capture_device,
                                           fps=args.fps, width=args.width, bitrate_kbps=args.bitrate))
    stopping = {"v": False}

    def _on_sigint(_sig, _frame):
        if stopping["v"]:                        # a SECOND Ctrl-C hard-quits (don't trap a wedged run)
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            raise KeyboardInterrupt
        stopping["v"] = True
        print("\n  … stopping (Ctrl-C again to force-quit)", file=sys.stderr)
    signal.signal(signal.SIGINT, _on_sigint)

    manifest: list = []           # [{seq, duration, kuri, path}] — grows in order
    seen: set = set()             # seqs already pushed

    def _push_ready(final: bool) -> None:
        """Push every complete segment not yet sent. While recording, hold back the LAST segment
        (ffmpeg may still be writing it); on the final pass ffmpeg has exited so all are complete."""
        durations = parse_local_durations(local_m3u8)
        segs = segment_files(session_dir)
        ready = segs if final else segs[:-1]
        for seq, path in ready:
            if seq in seen:
                continue
            with open(path, "rb") as fh:
                body = fh.read()
            if not body:
                continue                          # a truncated/partial temp file — skip, retry next pass
            if private:                           # encrypt BEFORE PUT — the media server stores ciphertext
                from content import hls_crypto
                body = hls_crypto.encrypt_segment(body, hls_key, seq)
            kuri = push.put_segment(sid, seq, body)
            manifest.append({"seq": seq, "duration": durations.get(seq, 4.0), "kuri": kuri,
                             "path": f"seg-{seq:05d}.ts"})
            seen.add(seq)
        manifest.sort(key=lambda m: m["seq"])
        if manifest:
            push.put_playlist(sid, hls_playlist(manifest, ended=final, key_line=key_line))

    last_hb = time.time()
    try:
        while not stopping["v"]:
            _push_ready(final=False)
            if _dir and time.time() - last_hb >= 10:   # keep the directory card fresh (phantom-live guard)
                _dir_heartbeat(_dir, book.book_uuid)
                last_hb = time.time()
            time.sleep(1.0)
        # stopping: let ffmpeg flush + rename its final segment (temp_file) before the last scan, so
        # the closing segment isn't dropped or pushed truncated.
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        _push_ready(final=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    ended = _now_iso()
    push.put_live_json({"status": "ended", "last_session": sid, "ended_at": ended})
    if _dir:
        _dir_announce_ended(_dir, book.book_uuid)
    _rebase_to_chain_root(stack, book)       # finalize reads the open record back → needs the live root
    fin = {}

    def _refile_finalize():                  # re-appliable: rereads the open record off the fresh root
        fin.clear()
        fin.update(stream.finalize_session(book, sid, segments=manifest, ended_at=ended,
                                           resolution=resolution, bitrate_kbps=args.bitrate,
                                           key=key, signer=signer))
        return [{"path": fin["path"], "change": "modified"}]

    _anchor_write(stack, book, signer, _refile_finalize)   # immutable posterity, anchored
    s = fin["session"]
    print(f"\n  ■ ended — {len(manifest)} segments, {s.get('duration_seconds', 0):.0f}s\n"
          f"    VOD: {url}\n    record: {fin['path']}", file=sys.stderr)
    print(fin["path"])
    return 0


def cmd_status(book, key, _signer, _args, stack=None) -> int:
    from content import stream
    sessions = stream.read_sessions(book, key=key)
    if not sessions:
        print("no sessions yet", file=sys.stderr)
        return 0
    latest = sessions[0]
    print(f"{latest['status']:6} {latest['name']}  started {latest['started_at']}"
          f"  {latest.get('segment_count', 0)} segs")
    return 0


def cmd_sessions(book, key, _signer, args, stack=None) -> int:
    from content import stream
    sessions = stream.read_sessions(book, key=key)
    if args.limit:
        sessions = sessions[:args.limit]
    for s in sessions:
        print(f"{s['started_at']}  [{s['status']}] {s['name']}  {s.get('segment_count', 0)} segs"
              f"  {s.get('title') or ''}")
    return 0


def cmd_url(book, key, _signer, args, stack=None) -> int:
    from content import stream
    viewer_base = os.environ.get("MNEM_VIEWER_BASE") or os.environ.get("MNEM_MEDIA_BASE") \
        or "http://127.0.0.1:8066"
    sid = args.session
    if not sid:
        sessions = stream.read_sessions(book, key=key)
        if not sessions:
            raise SystemExit("no sessions — nothing to link")
        sid = sessions[0]["name"]
    print(viewer_url(viewer_base, book.book_uuid, sid))
    return 0


def cmd_viewer(book, key, _signer, args, stack=None) -> int:
    from content import stream
    viewer_base = os.environ.get("MNEM_VIEWER_BASE") or os.environ.get("MNEM_MEDIA_BASE") \
        or "http://127.0.0.1:8066"
    sid = args.session
    title = args.title or "loops"
    if not sid:
        sessions = stream.read_sessions(book, key=key)
        if not sessions:
            raise SystemExit("no sessions — nothing to view")
        sid = sessions[0]["name"]
        title = args.title or sessions[0].get("title") or title
    html = stream.viewer_page(viewer_url(viewer_base, book.book_uuid, sid), title=title)
    if args.out:
        with open(os.path.expanduser(args.out), "w", encoding="utf-8") as fh:
            fh.write(html)
        print(args.out, file=sys.stderr)
    else:
        print(html)
    return 0


def _mint_capability(book_uuid: str) -> str:  # pragma: no cover — env-keyed
    """The media-server capability token for the book. Two sources, in order:

      1. MNEM_MS_CAPABILITY_FILE — a token a scoped, short-lived capability was SELF-SERVED into (via
         ops/request-capability.py: the custodian minted it and sealed it to your enc_key, you unwrapped
         it to this file). This is the SECURE path — the deployment master key never touches your box.
      2. MNEM_MS_CAPABILITY_KEY — the shared deployment capability key, to MINT a token locally. Only the
         custodian (or a dev box) holds this; a streamer should NOT (that's the gap request-capability.py
         closes). Kept for the custodian's own go-live + v1 dev.

    The stream write path authorizes by book, so a placeholder kuri is fine; TTL covers a long session."""
    cap_file = os.environ.get("MNEM_MS_CAPABILITY_FILE")
    if cap_file:
        try:
            with open(os.path.expanduser(cap_file), encoding="utf-8") as f:
                token = f.read().strip()
        except OSError as e:
            raise SystemExit(f"MNEM_MS_CAPABILITY_FILE {cap_file} unreadable ({e}) — run "
                             f"ops/request-capability.py to self-serve a capability there") from e
        if not token:
            raise SystemExit(f"MNEM_MS_CAPABILITY_FILE {cap_file} is empty — re-run ops/request-capability.py")
        # best-effort expiry check so a stale token fails fast with a clear message (not a 403 mid-stream)
        try:
            payload = token.split(".")[1]
            exp = int(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
            if exp <= int(time.time()):
                raise SystemExit(f"the self-served capability in {cap_file} has EXPIRED (exp={exp}) — "
                                 f"re-run ops/request-capability.py to get a fresh one")
        except (ValueError, KeyError, IndexError):
            pass                                            # unparseable → let the media server judge it
        return token
    from index.capability import CapabilityMinter
    key_hex = os.environ.get("MNEM_MS_CAPABILITY_KEY")
    if not key_hex:
        raise SystemExit("no capability: set MNEM_MS_CAPABILITY_FILE (self-served via "
                         "ops/request-capability.py) or MNEM_MS_CAPABILITY_KEY (the shared deployment key, "
                         "custodian/dev only)")
    minter = CapabilityMinter(bytes.fromhex(key_hex))
    return minter.mint(book_uuid, "blake3://" + "0" * 64, ttl_seconds=6 * 60 * 60)


def _open_directory():  # pragma: no cover — env-keyed live wiring
    """Open a handle to the shared LIVE-DIRECTORY book, or None if not configured. Env:
    MNEM_LIVE_DIRECTORY_BOOK_UUID / MNEM_LIVE_DIRECTORY_CHANNEL, and MNEM_LIVE_DIRECTORY_KEY_HEX for the
    directory book's OWN content key (per-book-key deployments; falls back to the stream key otherwise)."""
    duid = os.environ.get("MNEM_LIVE_DIRECTORY_BOOK_UUID")
    dch = os.environ.get("MNEM_LIVE_DIRECTORY_CHANNEL")
    if not (duid and dch):
        return None
    dbook, dkey, dsigner, _dstack = _build_book_from_env(duid, int(dch))
    dkh = os.environ.get("MNEM_LIVE_DIRECTORY_KEY_HEX")
    if dkh:
        dkey = bytes.fromhex(dkh)
    return dbook, dkey, dsigner


def _dir_announce_live(_dir, book, card, sid, started, title, signer, visibility="public"):  # pragma: no cover — live wiring
    """Best-effort: announce this stream LIVE in the directory. NEVER breaks the stream (the directory is
    discovery, the stream is the point) — a failure is logged and swallowed. `visibility` public (listed on
    loops.mnem.com) or granted (not publicly listed)."""
    from content import directory_card as dc
    dbook, dkey, dsigner = _dir
    try:
        dc.announce_live(dbook, book_uuid=book.book_uuid, channel_id=book.channel_id,
                         stream_id=card.get("stream_id", "stream"),
                         title=title or card.get("title") or card.get("stream_id", "stream"),
                         session_id=sid, started_at=started,
                         announced_by=getattr(signer, "ss58_address", str(signer)),
                         as_of_root_kuri=getattr(book, "root_kuri", None) or book.book_uuid,
                         niche=card.get("niche"), tagline=card.get("tagline"),
                         owner_username=card.get("owner_username"), visibility=visibility,
                         key=dkey, signer=dsigner)
        print(f"  · announced {visibility} in the directory", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"  · (directory announce failed, stream unaffected: {e})", file=sys.stderr)


def _dir_heartbeat(_dir, book_uuid):  # pragma: no cover — live wiring
    from content import directory_card as dc
    dbook, dkey, dsigner = _dir
    try:
        dc.heartbeat(dbook, book_uuid, key=dkey, signer=dsigner)
    except Exception:  # noqa: BLE001
        pass


def _dir_announce_ended(_dir, book_uuid):  # pragma: no cover — live wiring
    from content import directory_card as dc
    dbook, dkey, dsigner = _dir
    try:
        dc.announce_ended(dbook, book_uuid, key=dkey, signer=dsigner)
    except Exception as e:  # noqa: BLE001
        print(f"  · (directory end failed: {e})", file=sys.stderr)


def cmd_directory(book, key, signer, args, stack=None) -> int:
    """Render the PUBLIC 'LIVE now' listing for loops.mnem.com from the directory book — a rendered
    projection (HTML), never the sealed book itself. Sweeps phantom-live cards first (a crashed go-live
    never marks ended) so the list is honest, then renders each live row + a viewer-count poll."""
    from content import directory_card as dc
    if args.sweep:
        swept = dc.sweep_phantoms(book, key=key, signer=signer)
        if swept:
            print(f"swept {len(swept)} phantom-live card(s): {swept}", file=sys.stderr)
    live = dc.list_live(book, key=key)
    viewer_base = args.viewer_base or os.environ.get("MNEM_VIEWER_BASE") \
        or os.environ.get("MNEM_MEDIA_BASE") or "http://127.0.0.1:8066"
    html = dc.directory_index_page(live, viewer_base=viewer_base,
                                   title=args.title or "loops — what's on now")
    if args.out:
        with open(os.path.expanduser(args.out), "w", encoding="utf-8") as fh:
            fh.write(html)
        print(f"{args.out} ({len(live)} live)", file=sys.stderr)
    else:
        print(html)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Stream book operations (content.stream + media server).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def book_args(p):
        p.add_argument("--book-uuid", required=True)
        p.add_argument("--channel", required=True, type=int)

    p = sub.add_parser("provision", help="file the stream's directory card on a book")
    book_args(p)
    p.add_argument("--stream-id", required=True, help="stable id/slug for the stream")
    p.add_argument("--title", required=True)
    p.add_argument("--description", default=None)
    p.add_argument("--niche", default=None, help="e.g. coding")
    p.add_argument("--tagline", default=None)

    p = sub.add_parser("go-live", help="capture the screen and stream it live (Ctrl-C to stop)")
    book_args(p)
    p.add_argument("--title", default=None)
    p.add_argument("--capture-device", type=int, default=int(os.environ.get("MNEM_CAPTURE_DEVICE", "1")),
                   help="avfoundation screen device index (see `ffmpeg -f avfoundation -list_devices true -i ''`)")
    p.add_argument("--fps", type=int, default=10)
    p.add_argument("--width", type=int, default=1920)
    p.add_argument("--bitrate", type=int, default=2500, help="video bitrate in kbps")
    p.add_argument("--private", action="store_true",
                   help="announce the stream as 'granted' (NOT listed on the public loops.mnem.com directory)")

    p = sub.add_parser("status", help="the latest session's state")
    book_args(p)

    p = sub.add_parser("sessions", help="list sessions, newest first")
    book_args(p)
    p.add_argument("--limit", type=int, default=None)

    p = sub.add_parser("url", help="print the viewer URL for a session (default: latest)")
    book_args(p)
    p.add_argument("--session", default=None, help="session id (default: latest)")

    p = sub.add_parser("viewer", help="emit a self-contained watch page for a session (default: latest)")
    book_args(p)
    p.add_argument("--session", default=None, help="session id (default: latest)")
    p.add_argument("--title", default=None)
    p.add_argument("--out", default=None, help="write to this file (default: stdout)")

    p = sub.add_parser("directory", help="render the public 'LIVE now' listing from the directory book")
    book_args(p)   # --book-uuid/--channel point at the shared live-DIRECTORY book (not a stream book)
    p.add_argument("--viewer-base", default=None, help="public CDN origin, e.g. https://loops.mnem.com")
    p.add_argument("--title", default=None)
    p.add_argument("--out", default=None, help="write the HTML here (default: stdout)")
    p.add_argument("--sweep", action="store_true",
                   help="first re-file stale phantom-live cards to ended (a crashed go-live never did)")
    return ap


COMMANDS = {"provision": cmd_provision, "go-live": cmd_go_live, "status": cmd_status,
            "sessions": cmd_sessions, "url": cmd_url, "viewer": cmd_viewer, "directory": cmd_directory}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    book, key, signer, stack = _build_book_from_env(args.book_uuid, args.channel)
    return COMMANDS[args.cmd](book, key, signer, args, stack=stack)


def _build_book_from_env(book_uuid: str, channel_id: int):  # pragma: no cover — live-chain wiring
    """The deployment's TreeBook for (book_uuid, channel) + content key + owner signer, from env —
    identical wiring to ops/timeline.py."""
    from substrateinterface import Keypair, SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.crypto import generate_key

    rpc = os.environ["MNEM_RPC"]
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    owner_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    si = SubstrateInterface(url=rpc)
    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")
    if cloud_ref:
        cfg = default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref,
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    else:
        cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    # MASTER-INDEX write-through: on a cloud deployment the authoritative index is on the content node
    # (MNEM_SHARED_INDEX_URL) — tee the projection there so stream cards/sessions aren't stranded in a
    # divergent LOCAL index the media server never reads. `pusher_from_env` is a no-op (None) when unset.
    from content.index_sync import pusher_from_env
    index_pusher = pusher_from_env(chain_sign=lambda m: owner_kp.sign(m).hex(), address=owner_kp.ss58_address)
    stack = build_stack(cfg, chain_client=si, content_key=key, index_pusher=index_pusher)
    # Return the STACK too — provision/go-live need it to ANCHOR (stack.anchor_book), the fix for the
    # filed-but-not-anchored bug. Read-only commands ignore it.
    return stack._book(book_uuid, channel_id), stack.key_for(book_uuid), owner_kp, stack


if __name__ == "__main__":
    raise SystemExit(main())
