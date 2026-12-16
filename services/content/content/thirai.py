"""thirai (PLAT-1) — twitch for conversations: a saved session becomes a WATCHABLE replay,
published deliberately (docs/cloud-orchestration-plan.md §6; docs/mnem-platform-plan.md PLAT-1).

v1 is honest about what it is: **recorded, then published** — no live infra. The recording already
exists (every session lands sealed in the operator's book via `file_conversation`); thirai adds:

1. **The replay page** (`replay_page`): a transcript rendered as a self-contained HTML player —
   messages reveal one by one (play/pause/speed/skip, plain inline JS, no dependencies, no
   network). The "video" of v1 is the replay itself; an MP4 render can come later without changing
   the model (same transcript in, a different artifact out).
2. **The broadcast act** (`broadcast`): an EXPLICIT, redaction-gated egress — the operator names
   the redacted transcript (a conversation may name people, paths, keys: the REDACTION IS THE
   GATE — `redaction` must say what was done, even if "none needed"), the replay page is built,
   and it publishes through `content.publisher` (EP registry, verifiable bundle, the publication
   ledger). The custodian's thirai surface (a canvas site) lists what's been broadcast; viewers
   stream the pinned page — the custodian's cost, by design.
"""
from __future__ import annotations

import html as _html
import json
import re
from typing import Any, Callable, Optional

from . import publisher

_TURN_SPLIT = re.compile(r"\n\s*\n")   # blank-line paragraphs = the reveal units (format-agnostic)


def transcript_turns(transcript_md: str) -> list:
    """A transcript (freeform markdown) → reveal units: paragraph blocks, in order. Deliberately
    format-agnostic — any saved conversation replays, however it was written."""
    return [t.strip() for t in _TURN_SPLIT.split(transcript_md or "") if t.strip()]


def replay_page(transcript_md: str, *, title: str, redaction: str) -> str:
    """The watchable artifact: a single self-contained HTML page that replays the transcript
    paragraph by paragraph. Everything is ESCAPED (a transcript is content, never markup); the
    redaction note is shown to viewers — provenance of what they are NOT seeing."""
    turns = transcript_turns(transcript_md)
    if not turns:
        raise ValueError("an empty transcript has nothing to replay")
    e = _html.escape
    payload = json.dumps([e(t) for t in turns])
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<style>
 body{{max-width:44rem;margin:2rem auto;font:16px/1.6 system-ui;padding:0 1rem}}
 #turns p{{white-space:pre-wrap;border-left:3px solid #ddd;padding:.4rem .8rem;margin:.6rem 0;
          opacity:0;transition:opacity .4s}}
 #turns p.shown{{opacity:1}}
 #bar{{position:sticky;top:0;background:#fff;padding:.5rem 0;border-bottom:1px solid #eee}}
 button{{font:inherit;padding:.2rem .8rem}}
</style></head><body>
<div id="bar"><strong>{e(title)}</strong> ·
 <button id="play">▶ play</button>
 <button id="skip">⏭ show all</button>
 <select id="speed"><option value="1600">slow</option><option value="900" selected>normal</option>
 <option value="400">fast</option></select>
 <span id="pos"></span>
 <div><small>redaction: {e(redaction)}</small></div></div>
<div id="turns"></div>
<script>
const TURNS = {payload};
const box = document.getElementById("turns"), pos = document.getElementById("pos");
TURNS.forEach(t => {{ const p = document.createElement("p"); p.innerHTML = t; box.appendChild(p); }});
const ps = [...box.children]; let i = 0, timer = null;
function show(n) {{ while (i < n && i < ps.length) {{ ps[i].classList.add("shown"); i++; }}
  pos.textContent = ` ${{i}}/${{ps.length}}`; if (i >= ps.length) pause(); }}
function tick() {{ show(i + 1); }}
function play() {{ pause(); timer = setInterval(tick, +document.getElementById("speed").value);
  document.getElementById("play").textContent = "⏸ pause";
  document.getElementById("play").onclick = pause; }}
function pause() {{ if (timer) clearInterval(timer); timer = null;
  document.getElementById("play").textContent = "▶ play";
  document.getElementById("play").onclick = play; }}
document.getElementById("play").onclick = play;
document.getElementById("skip").onclick = () => show(ps.length);
show(1);
</script></body></html>"""


REPLAYS_PREFIX = "/replays/"


def broadcast(book: Any, *, session_id: str, transcript_md: str, title: str, redaction: str,
              key: bytes, signer: Any, published_at: str,
              pinner: Callable[[dict, dict], str], policy: str = "EP-1") -> dict:
    """The thirai egress act — EXPLICIT and redaction-gated (run only after operator confirmation):
    build the replay page from the (already-redacted) transcript, file it under `/replays/` in the
    broadcaster's book, and PUBLISH that replay through the publisher (verifiable bundle → pinned
    CID → publication ledger). `redaction` is REQUIRED — state what was removed, or explicitly
    "none needed" — and travels on the public page itself. Returns the publication yObj."""
    if not (redaction or "").strip():
        raise ValueError("broadcast requires a redaction note — say what was removed, "
                         "or explicitly 'none needed'; a conversation may name people, paths, keys")
    if not published_at or len(published_at) < 10:
        raise ValueError("published_at must be a full ISO date/datetime — it is the shard key for "
                         "the replay path and the publication ledger")
    page = replay_page(transcript_md, title=title, redaction=redaction)
    path = f"{REPLAYS_PREFIX}{published_at[:7]}/{published_at[8:10]}/{session_id}/index.html"
    book.file(path, page.encode("utf-8"), key=key, signer=signer, ytype="/ytypes/document/")
    return publisher.publish(book, path.rsplit("/", 1)[0], key=key, signer=signer,
                             published_at=published_at, pinner=pinner, policy=policy,
                             name=f"broadcast-{session_id[:12]}")
