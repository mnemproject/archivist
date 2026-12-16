"""The two pages a link holder sees — the drop page (upload links) and the listing (read links) — plus the
refusal page. Plain HTML, one stylesheet and one script served from the drive itself (no inline script,
so the content security policy can forbid every other source). Everything interpolated is escaped.
"""
from __future__ import annotations

import functools
import hashlib
import html
from urllib.parse import quote
from typing import Any, Optional

from content import drive_types
from content.drive_link import human_bytes

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self'; "
       "connect-src 'self' https://storage.googleapis.com; form-action 'none'; frame-ancestors 'none'; "
       "base-uri 'none'")


def headers() -> dict:
    return {"Content-Security-Policy": CSP, "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def _q(path: str) -> str:
    """A path as a query value: URL-encoded (`&`, `#`, `+`, `%` survive), then HTML-escaped."""
    return _e(quote(str(path), safe="/"))


@functools.lru_cache(maxsize=None)
def _v(name: str) -> str:
    """`/static/<name>?v=<content hash>`: a changed asset is a new URL, so a deploy never pairs a new page with
    a cached old script or stylesheet."""
    return f"/static/{name}?v={hashlib.sha256(static(name)[0].encode('utf-8')).hexdigest()[:12]}"


def _shell(title: str, body: str, *, script: Any = False) -> str:
    """`script`: True loads the drop page's script, a name (`view.js`) loads that one, False none."""
    name = "drop.js" if script is True else (script or "")
    js = f'<script src="{_v(name)}" defer></script>' if name else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="referrer" content="no-referrer"><title>{_e(title)}</title>'
            f'<link rel="stylesheet" href="{_v("tokens.css")}">'
            f'<link rel="stylesheet" href="{_v("drive.css")}">{js}</head><body>'
            f'<header class="bar"><span class="mark">mnemdrive</span></header>'
            f'{body}<footer>mnemdrive · files are sealed into a mnem archive, '
            f'encrypted, under its custodian\'s care</footer></body></html>')


def _when(iso_text: str) -> str:
    """`2026-12-17T08:52:51Z` → `17 Dec 2026, 08:52 UTC`; anything else as given."""
    import datetime as _dt
    try:
        t = _dt.datetime.strptime(str(iso_text), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return str(iso_text)
    return f'{t.day} {t.strftime("%b %Y, %H:%M")} UTC'


def _count(n: int, what: str) -> str:
    return f'{int(n)} {what}{"" if int(n) == 1 else "s"}'


def _facts(rows: list) -> str:
    return '<dl class="facts">' + "".join(f'<div><dt>{_e(k)}</dt><dd>{v}</dd></div>' for k, v in rows) + '</dl>'


def upload_page(record: dict, token: str) -> str:
    left = int(record.get("max_total_bytes", 0)) - int(record.get("bytes_uploaded", 0))
    folders = bool(record.get("preserve_folders"))
    received = int(record.get("files_uploaded", 0))
    types = record.get("allow_types")
    exts = drive_types.extensions(types) if types else []
    # What the link takes: one line, and the full list of extensions folded away under it.
    takes = ('<details class="takes"><summary><span class="k">Takes</span>'
             f'<span class="v">{_e(drive_types.describe(types))}</span>'
             f'<span class="n">{len(exts)} file kinds</span></summary>'
             '<ul class="exts">' + "".join(f"<li>.{_e(x)}</li>" for x in exts) + '</ul></details>'
             ) if types else ""
    accept = f' accept="{_e(",".join("." + x for x in exts))}"' if types else ""
    body = (f'<main data-token="{_e(token)}" data-max-file="{int(record.get("max_file_bytes", 0))}"'
            f' data-folders="{1 if folders else 0}" data-types="{_e(",".join(exts))}">'
            f'<p class="kicker">Send files</p>'
            f'<h1>Into <code>{_e(record["path"])}</code></h1>'
            + _facts([
                ("Open until", _e(_when(record["expires_at"]))),
                ("Each file", "up to " + _e(human_bytes(int(record.get("max_file_bytes", 0))))),
                ("Left on this link", _e(human_bytes(max(0, left)))),
                ("Received", f'{received} file{"" if received == 1 else "s"}'),
            ]) + takes +
            f'<p class="guide">Large files go up in pieces, side by side, and several files at once. When a '
            f'file has arrived the drive <b>seals</b> it: it encrypts it into the archive, one file at a '
            f'time. Once a file says <i>arrived</i>, the drive has it: you can close this page and it carries on saving. '
            f'Close it only after every file has arrived; a file still sending stops when the page closes.</p>'
            f'<div class="drop" id="drop"><p>Drop files or whole folders here — a folder keeps its folders.</p>'
            f'<input type="file" id="files" multiple{accept}><input type="file" id="folder" multiple webkitdirectory>'
            + ('<button type="button" class="pick" data-for="folder">Choose a folder</button>'
               '<button type="button" class="pick" data-for="files">Choose files</button>' if folders else
               '<button type="button" class="pick" data-for="files">Choose files</button>'
               '<button type="button" class="pick" data-for="folder">Choose a folder</button>') +
            f'</div>'
            f'<ul id="queue"></ul>'
            f'<h2 id="here-h" hidden>Already here, sent through this link</h2><ul id="here"></ul></main>')
    return _shell("Send files", body, script=True)


def listing_page(record: dict, token: str, path: str, items: list) -> str:
    rows = []
    scope = record["path"]
    if path != scope:
        parent = path.rsplit("/", 1)[0] or "/"
        rows.append(f'<li class="up"><a href="?path={_q(parent)}">↑ up</a></li>')
    for it in items:
        if it["type"] == "folder":
            rows.append(f'<li class="folder"><a href="?path={_q(it["path"])}">{_e(it["name"])}/</a></li>')
        else:
            href = f'{_e(token)}/d?path={_q(it["path"])}'
            view = (f'<a class="view" href="{_e(token)}/v?path={_q(it["path"])}" '
                    f'aria-label="View {_e(it["name"])}">View</a>'
                    if view_kind(it.get("mime"), it["name"]) else "")
            kind = view_kind(it.get("mime"), it["name"])
            pic = (f'<img class="thumb" src="{_e(token)}/t?path={_q(it["path"])}" alt="" loading="lazy" '
                   f'width="48" height="48">' if it.get("thumb") else
                   f'<span class="thumb none" aria-hidden="true">{_e((kind or "file")[:5])}</span>')
            rows.append(f'<li class="file"><span class="who">{pic}<a class="fname" href="{href}" download>'
                        f'{_e(it["name"])}</a></span>'
                        f'<span class="side-dl"><span class="size">{_e(human_bytes(int(it.get("size") or 0)))}'
                        f'</span>{view}<a class="dl" href="{href}" download '
                        f'aria-label="Download {_e(it["name"])}">Download</a></span></li>')
    if not items:
        rows.append('<li class="empty">Nothing to show here.</li>')
    body = (f'<main><p class="kicker">Shared with you</p><h1><code>{_e(path)}</code></h1>'
            + _facts([("Open until", _e(_when(record["expires_at"]))),
                      ("Here", _count(sum(1 for it in items if it["type"] != "folder"), "file"))]) +
            f'<p class="guide">Read only. Each file downloads as it was sent, unsealed for you by the '
            f'drive.</p>'
            f'<ul class="list">{"".join(rows)}</ul></main>')
    return _shell("Shared files", body, script="list.js" if any(it.get("thumb") for it in items) else False)


# ---- the viewer: one file, shown the way its type is shown ------------------------------------------------
# What a browser can show IN the page, by type. Bytes are served inline only for these (app._INLINE_MIMES is
# this set), always with `nosniff` and a sandbox policy, so a file can never run as a page. SVG and HTML are
# deliberately absent: they can carry script. The viewer shows text as an escaped excerpt in its own page;
# `text/plain` stays servable inline (as before: nosniff, sandboxed, utf-8) for the signed-in files page.
VIDEO_MIMES = frozenset({"video/mp4", "video/webm", "video/quicktime", "video/ogg"})
AUDIO_MIMES = frozenset({"audio/mpeg", "audio/mp4", "audio/x-m4a", "audio/aac", "audio/ogg", "audio/wav",
                         "audio/x-wav", "audio/flac", "audio/webm"})
IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif", "image/heic",
                         "image/heif"})
PDF_MIMES = frozenset({"application/pdf"})
TEXT_MIMES = frozenset({"text/plain", "text/markdown", "text/csv", "application/json", "text/vtt"})
INLINE_MIMES = VIDEO_MIMES | AUDIO_MIMES | IMAGE_MIMES | PDF_MIMES | frozenset({"text/plain"})
TEXT_EXCERPT = 256 * 1024          # how much of a text file the viewer shows
# extensions `mimetypes` does not know everywhere (it differs by platform); checked first
_EXT_MIME = {"mov": "video/quicktime", "m4v": "video/mp4", "mp4": "video/mp4", "webm": "video/webm",
             "heic": "image/heic", "heif": "image/heif", "avif": "image/avif", "webp": "image/webp",
             "m4a": "audio/mp4", "mp3": "audio/mpeg", "flac": "audio/flac", "opus": "audio/ogg",
             "ogg": "audio/ogg", "wav": "audio/wav", "aac": "audio/aac", "md": "text/markdown",
             "csv": "text/csv", "txt": "text/plain", "json": "application/json", "vtt": "text/vtt",
             "pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
             "gif": "image/gif"}


def file_mime(mime: Optional[str], name: str) -> str:
    """The type a file is shown as: the one its record names, else the one its name says. A record whose type is
    generic (`application/octet-stream`, what a browser sends when it does not know) falls back to the name."""
    m = (mime or "").split(";", 1)[0].strip().lower()
    if m and m != "application/octet-stream":
        return m
    ext = str(name).rsplit(".", 1)[-1].lower() if "." in str(name) else ""
    if ext in _EXT_MIME:
        return _EXT_MIME[ext]
    import mimetypes
    return mimetypes.guess_type(str(name))[0] or "application/octet-stream"


def view_kind(mime: Optional[str], name: str) -> Optional[str]:
    """`video` / `audio` / `image` / `pdf` / `text`, or None for a file the viewer only offers to download."""
    m = file_mime(mime, name)
    for kind, mimes in (("video", VIDEO_MIMES), ("audio", AUDIO_MIMES), ("image", IMAGE_MIMES),
                        ("pdf", PDF_MIMES), ("text", TEXT_MIMES)):
        if m in mimes:
            return kind
    return None


_KIND_WORD = {"video": "Video", "audio": "Audio", "image": "Picture", "pdf": "PDF", "text": "Text"}


def viewer_page(record: dict, token: str, path: str, *, name: str, size: int, mime: str,
                text: Optional[str] = None, folder: Optional[str] = None, thumb: bool = False) -> str:
    """One shared file, shown by its type. `folder` (a folder link's place the file sits in) adds a way back.
    `text` is the escaped-on-render excerpt of a text file (at most TEXT_EXCERPT bytes of it)."""
    kind = view_kind(mime, name)
    base = f"/l/{quote(token, safe='')}"
    dl = f"{base}/d?path={_q(path)}"
    inline = f"{dl}&amp;inline=1"
    cant = ('<p class="cant" id="cant" hidden>This browser cannot play this file here. '
            'Download it to open it on your device.</p>')
    if kind == "video":
        poster = f' poster="{base}/t?path={_q(path)}"' if thumb else ""
        stage = (f'<div class="stage video"><video id="media" controls playsinline preload="metadata" '
                 f'src="{inline}"{poster}></video></div>{cant}')
    elif kind == "audio":
        stage = f'<div class="stage audio"><audio id="media" controls preload="metadata" src="{inline}"></audio></div>{cant}'
    elif kind == "image":
        stage = (f'<div class="stage image"><a href="{inline}" target="_blank" rel="noopener" '
                 f'title="Open full size"><img id="media" src="{inline}" alt="{_e(name)}"></a></div>{cant}')
    elif kind == "pdf":
        stage = (f'<div class="stage card"><p>A PDF document. It opens in your browser\'s own viewer.</p>'
                 f'<a class="open" href="{inline}" target="_blank" rel="noopener">Open the PDF</a></div>')
    elif kind == "text" and text is not None:
        more = ('<p class="note">Only the first part is shown here. Download it for the whole file.</p>'
                if size > TEXT_EXCERPT else "")
        stage = f'<pre class="stage text">{_e(text)}</pre>{more}'
    else:
        stage = ('<div class="stage card"><p>This file is not shown in the browser. Download it to open it '
                 'on your device.</p></div>')
    back = (f'<p class="back"><a href="{base}?path={_q(folder)}">← <code>{_e(folder)}</code></a></p>'
            if folder else "")
    body = (f'<main class="viewer">{back}<p class="kicker">Shared with you · {_e(_KIND_WORD.get(kind or "", "File"))}</p>'
            f'<h1 class="fname">{_e(name)}</h1>{stage}'
            f'<div class="actions"><a class="dl" href="{dl}" download aria-label="Download {_e(name)}">Download</a>'
            f'</div>'
            + _facts([("Size", _e(human_bytes(int(size or 0)))),
                      ("Open until", _e(_when(record["expires_at"])))]) +
            '</main>')
    return _shell(name, body, script="view.js" if kind in ("video", "audio", "image") else False)


LIST_SCRIPT = r"""
// A picture with no preview of its own (a screenshot, an edited photo) shows its kind instead of a broken image.
(function () {
  function swap(img) {
    var s = document.createElement('span');
    s.className = 'thumb none'; s.setAttribute('aria-hidden', 'true'); s.textContent = 'image';
    img.replaceWith(s);
  }
  Array.prototype.forEach.call(document.querySelectorAll('img.thumb'), function (img) {
    if (img.complete && !img.naturalWidth) swap(img);
    else img.addEventListener('error', function () { swap(img); });
  });
})();
"""


VIEW_SCRIPT = r"""
// The viewer's one job in script: say so when this browser cannot show the file (an iPhone video in a browser
// without HEVC, a HEIC picture outside Safari), instead of leaving a black box. No other behaviour.
(function () {
  var m = document.getElementById('media'), cant = document.getElementById('cant');
  if (!m || !cant) return;
  function no() { cant.hidden = false; }
  m.addEventListener('error', no);
  if (m.tagName === 'VIDEO') {
    // a codec the browser cannot decode may still load its metadata: sound plays, the picture stays black
    m.addEventListener('loadedmetadata', function () { if (!m.videoWidth && !m.videoHeight) no(); });
  }
  if (m.tagName === 'IMG' && m.complete && !m.naturalWidth) no();
})();
"""


def refusal(detail: str) -> str:
    return _shell("mnemdrive", f'<main><p class="kicker">mnemdrive</p><h1>This link does not open</h1>'
                              f'<p class="refused">{_e(detail)}</p>'
                              f'<p class="guide">Ask the person who sent it for a new one.</p></main>')


STYLE = """
/* the drive's own layout over mnem's design tokens (tokens.css, served first): white paper, ink rules as
   structure, electric blue accent, flat — no radii, no shadows. Identifiers in mono, guidance in serif. */
*{box-sizing:border-box}
html{background:var(--paper)}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.55 var(--font-body)}
::selection{background:var(--selection-bg)}
.bar{display:flex;align-items:baseline;gap:.6rem;max-width:50rem;margin:0 auto;padding:1.1rem 1rem .9rem;
  border-bottom:2px solid var(--rule)}
.bar .mark{font:700 1.2rem/1 var(--font-display);letter-spacing:-.015em}
.bar .what{font:600 .72rem/1 var(--font-mono);color:var(--accent);text-transform:uppercase;letter-spacing:.12em}
main{max-width:50rem;margin:0 auto;padding:1.75rem 1rem 2.5rem}
.kicker{margin:0 0 .35rem;font:600 .72rem/1 var(--font-mono);text-transform:uppercase;letter-spacing:.12em;
  color:var(--ink-faint)}
h1{font:650 1.75rem/1.2 var(--font-display);margin:0 0 1.1rem;letter-spacing:-.015em;overflow-wrap:anywhere}
h1 code{font:600 .82em/1.2 var(--font-mono);color:var(--accent)}
h2{font:600 .72rem/1 var(--font-mono);text-transform:uppercase;letter-spacing:.12em;color:var(--ink-muted);
  margin:2.25rem 0 0;padding-bottom:.55rem;border-bottom:1px solid var(--rule)}
code{font-family:var(--font-mono);font-size:.92em}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(10rem,1fr));margin:0 0 1.25rem;
  border-top:1px solid var(--rule);border-left:1px solid var(--line)}
.facts div{padding:.65rem .8rem;border-right:1px solid var(--line);border-bottom:1px solid var(--line)}
.facts dt{font:600 .66rem/1.2 var(--font-mono);text-transform:uppercase;letter-spacing:.1em;color:var(--ink-faint);
  margin-bottom:.3rem}
.facts dd{margin:0;font:500 .95rem/1.3 var(--font-mono);overflow-wrap:anywhere}
.takes{border:1px solid var(--line);border-top:0;margin:-1.25rem 0 1.25rem}
.takes summary{display:flex;flex-wrap:wrap;align-items:baseline;gap:.35rem .8rem;padding:.65rem .8rem;cursor:pointer;
  list-style:none}
.takes summary::-webkit-details-marker{display:none}
.takes summary::before{content:"▸";color:var(--ink-faint);font-size:.8rem;transition:transform .15s}
.takes[open] summary::before{transform:rotate(90deg)}
.takes .k{font:600 .66rem/1.2 var(--font-mono);text-transform:uppercase;letter-spacing:.1em;color:var(--ink-faint)}
.takes .v{font:500 .95rem/1.3 var(--font-mono);color:var(--ink)}
.takes .n{font:500 .74rem/1.3 var(--font-mono);color:var(--ink-faint);margin-left:auto}
.takes summary:hover .n{color:var(--accent)}
.takes .exts{display:flex;flex-wrap:wrap;gap:.3rem;list-style:none;margin:0;padding:.2rem .8rem .8rem}
.takes .exts li{font:500 .74rem/1 var(--font-mono);color:var(--ink-muted);border:1px solid var(--line);padding:.3rem .4rem}
.guide,.where,.limits,.note{font:1rem/1.6 var(--font-serif);color:var(--ink-muted);max-width:40rem}
.guide b{color:var(--ink);font-weight:600}
.refused{font:500 .95rem/1.5 var(--font-mono);color:var(--critical);border-left:2px solid var(--critical);
  padding:.4rem .8rem;background:var(--critical-wash)}
.drop{display:block;border:1px dashed var(--line-strong);padding:2.25rem 1rem;text-align:center;margin:1.5rem 0;
  background:var(--paper-sunken);transition:border-color var(--t-fast),background var(--t-fast)}
.drop.over{border:1px solid var(--accent);background:var(--accent-wash)}
.drop p{margin:0 0 1.1rem;font:1rem/1.5 var(--font-serif);color:var(--ink-muted)}
.drop input{display:none}
button{border-radius:var(--radius)}
button:focus-visible,a:focus-visible{outline:2px solid var(--focus-ring-color);outline-offset:2px}
button.pick{font:600 .9rem/1 var(--font-body);background:var(--paper);border:1px solid var(--ink);color:var(--ink);
  padding:.7rem 1.2rem;margin:.25rem;cursor:pointer;transition:background var(--t-fast),border-color var(--t-fast)}
button.pick:first-of-type{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
button.pick:hover{border-color:var(--accent)}
button.pick:first-of-type:hover{background:var(--accent-deep);border-color:var(--accent-deep)}
ul{list-style:none;padding:0;margin:0}
#queue li,#here li,.list li{display:flex;justify-content:space-between;align-items:center;gap:1rem;
  padding:.75rem 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
.name{flex:1;min-width:0;font:500 .9rem/1.4 var(--font-mono)}
.batch .name{font-weight:700}
.side{display:flex;flex-direction:column;align-items:flex-end;gap:.35rem;min-width:14rem}
.state,.size{color:var(--ink-muted);font:500 .78rem/1.35 var(--font-mono);text-align:right}
.state.done{color:var(--ok)}
.state.failed{color:var(--critical)}
.state.sealing{color:var(--accent)}
progress{-webkit-appearance:none;appearance:none;width:14rem;height:4px;border:0;background:var(--line);
  accent-color:var(--accent)}
progress::-webkit-progress-bar{background:var(--line)}
progress::-webkit-progress-value{background:var(--accent)}
progress::-moz-progress-bar{background:var(--accent)}
progress.seal::-webkit-progress-value{background:var(--ok)}
progress.seal::-moz-progress-bar{background:var(--ok)}
button.act{font:600 .74rem/1 var(--font-body);background:var(--paper);border:1px solid var(--line-strong);
  color:var(--ink);padding:.4rem .65rem;cursor:pointer}
button.act:hover{border-color:var(--accent);color:var(--accent)}
button.act:disabled{opacity:.5;cursor:default}
.list li a{font:500 .9rem/1.4 var(--font-mono)}
.side-dl{display:flex;align-items:center;gap:1rem;flex-shrink:0}
.list li a.dl{font:600 .85rem/1 var(--font-body);background:var(--accent);border:1px solid var(--accent);
  color:var(--accent-ink);padding:.55rem 1rem;border-radius:var(--radius);white-space:nowrap}
.list li a.dl:hover{background:var(--accent-deep);border-color:var(--accent-deep);text-decoration:none}
@media (max-width:30rem){.list li.file{flex-wrap:wrap}.side-dl{width:100%;justify-content:space-between}}
.list li .who{display:flex;align-items:center;gap:.75rem;min-width:0;flex:1}
.thumb{width:48px;height:48px;flex-shrink:0;object-fit:cover;border:1px solid var(--line);background:var(--paper-sunken)}
.thumb.none{display:flex;align-items:center;justify-content:center;font:600 .58rem/1 var(--font-mono);
  text-transform:uppercase;letter-spacing:.08em;color:var(--ink-faint)}
.list li a.view{font:600 .85rem/1 var(--font-body);border:1px solid var(--ink);color:var(--ink);
  padding:.55rem 1rem;border-radius:var(--radius);white-space:nowrap}
.list li a.view:hover{border-color:var(--accent);color:var(--accent);text-decoration:none}

.viewer .back{margin:0 0 1rem;font:500 .85rem/1.4 var(--font-mono)}
.viewer h1.fname{font:650 1.35rem/1.25 var(--font-display)}
.stage{margin:0 0 1rem;border:1px solid var(--line)}
.stage.video{background:#000;line-height:0}
.stage.video video{display:block;width:100%;max-height:68vh;background:#000}
.stage.audio{padding:1.25rem 1rem;background:var(--paper-sunken)}
.stage.audio audio{width:100%}
.stage.image{background:var(--paper-sunken);text-align:center;line-height:0}
.stage.image img{max-width:100%;max-height:68vh;height:auto;object-fit:contain}
.stage.text{margin:0 0 1rem;padding:1rem;max-height:70vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;
  font:.85rem/1.55 var(--font-mono);background:var(--paper-sunken)}
.stage.card{padding:2rem 1rem;text-align:center;background:var(--paper-sunken)}
.stage.card p{margin:0 0 1rem;font:1rem/1.5 var(--font-serif);color:var(--ink-muted)}
.stage.card a.open{display:inline-block;font:600 .9rem/1 var(--font-body);border:1px solid var(--ink);color:var(--ink);
  padding:.7rem 1.2rem}
.cant{font:1rem/1.5 var(--font-serif);color:var(--critical);border-left:2px solid var(--critical);padding:.4rem .8rem;
  background:var(--critical-wash);margin:0 0 1rem}
.viewer .actions{margin:0 0 1.25rem}
.viewer .actions a.dl{display:inline-block;font:600 .9rem/1 var(--font-body);background:var(--accent);
  border:1px solid var(--accent);color:var(--accent-ink);padding:.75rem 1.4rem}
.viewer .actions a.dl:hover{background:var(--accent-deep);text-decoration:none}
@media (max-width:600px){main.viewer{padding:1rem .75rem 2rem}.stage.video,.stage.image{margin-left:-.75rem;
  margin-right:-.75rem;border-left:0;border-right:0}.viewer .actions a.dl{display:block;text-align:center}}
.list li.empty{font:1rem/1.5 var(--font-serif);color:var(--ink-faint)}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
footer{max-width:50rem;margin:0 auto;padding:1rem 1rem 2rem;color:var(--ink-faint);font:.72rem/1.5 var(--font-mono);
  border-top:1px solid var(--line)}
@media (max-width:600px){
  h1{font-size:1.4rem}
  #queue li,#here li{flex-direction:column;align-items:stretch;gap:.4rem}
  .side{align-items:flex-start;min-width:0}
  .state{text-align:left}
  progress{width:100%}
}
"""

SCRIPT = r"""
(() => {
  const main = document.querySelector('main[data-token]');
  if (!main) return;
  const base = location.pathname.replace(/\/$/, '');
  const maxFile = Number(main.dataset.maxFile || 0);
  // the link's file-type filter, as a courtesy before sending: the drive judges the name and the bytes again
  const types = (main.dataset.types || '').split(',').filter(Boolean);
  const extOf = (n) => { const f = n.normalize('NFKC').replace(/^.*[\/\\]/, '').replace(/[ .\t]+$/, '').toLowerCase();
                         const m = /\.([^.]+)$/.exec(f); return m && f.lastIndexOf('.') > 0 ? m[1].trim() : ''; };
  const queue = document.getElementById('queue');
  const here = document.getElementById('here');
  const hereH = document.getElementById('here-h');
  const pickFiles = document.getElementById('files');
  const pickFolder = document.getElementById('folder');
  const drop = document.getElementById('drop');
  const CHUNK = 64 * 1024 * 1024;               // a multiple of 256 KiB, as GCS requires
  // A session takes its bytes in order, so one session is one connection's worth of speed. A large file
  // is therefore sent as PIECES side by side (the drive joins them), and several files go at once; every
  // PUT, whichever file or piece it belongs to, takes one of STREAMS slots, so the line is never asked
  // to carry more than that many at a time however much is queued.
  const STREAMS = 6;                            // PUTs in flight at once, across every file and piece
  const FILES = 3;                              // files being sent at once
  const PIECES = 6;                             // pieces a large file is sent in (the drive allows 8)
  const PIECE_FROM = 256 * 1024 * 1024;         // a file smaller than this goes as one piece
  // THE DISK IS READ ONE PIECE AT A TIME. Six PUTs streaming six far-apart slices of one file make the
  // browser read all six places at once, in small blocks; on a spinning or USB disk that is seek after
  // seek, and the upload ran slower than one stream did. So each 64 MiB step is read whole into memory,
  // one read at a time across every file and piece, and only the SENDING runs side by side.
  let reading = Promise.resolve();
  const readWhole = (blob) => {
    const turn = reading.then(() => blob.arrayBuffer());
    reading = turn.catch(() => {});
    return turn;
  };
  let free = STREAMS; const queued = [];
  const slot = () => free > 0 ? (free--, Promise.resolve()) : new Promise((ok) => queued.push(ok));
  const unslot = () => { const next = queued.shift(); if (next) next(); else free++; };
  const LONG = 90 * 1000;                       // archiving longer than this gets a word of reassurance

  const fmt = (n) => {
    const u = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0; while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
    return (i ? n.toFixed(1) : String(n)) + ' ' + u[i];
  };
  const eta = (s) => s < 60 ? Math.max(1, Math.ceil(s)) + ' s' : s < 3600 ? Math.ceil(s / 60) + ' min'
    : (s / 3600).toFixed(1) + ' h';
  const wait = (ms) => new Promise((ok) => setTimeout(ok, ms));

  // uploads this browser sent that are not kept yet, so a reload can still offer "Resume saving". Only the
  // tab that sent a file holds its ticket; kept here (this site's storage, this link only) until the file is
  // kept, cancelled or gone. Storage may be off (private window): then it is simply not remembered.
  const HELD = 'mnemdrive.held';
  const WEEK = 7 * 24 * 3600 * 1000;              // the draft bucket deletes a draft after 7 days
  const unsaved = {
    every() {
      try {
        return (JSON.parse(localStorage.getItem(HELD) || '[]') || [])
          .filter((h) => h && h.upload && Date.now() - (h.at || 0) < WEEK);
      } catch (e) { return []; }
    },
    all() { return this.every().filter((h) => h.base === base); },
    write(list) {
      try {
        const others = this.every().filter((h) => h.base !== base);
        localStorage.setItem(HELD, JSON.stringify(others.concat(list)));
      } catch (e) { /* not remembered */ }
    },
    add(h) { this.write(this.all().filter((x) => x.upload !== h.upload).concat([{...h, base, at: Date.now()}])); },
    drop(upload) { this.write(this.all().filter((x) => x.upload !== upload)); },
  };

  // one row: the name, then a side column (state line + progress bar) and one action button
  function row(list, name) {
    const li = document.createElement('li');
    const n = document.createElement('span'); n.className = 'name'; n.textContent = name;
    const side = document.createElement('span'); side.className = 'side';
    const state = document.createElement('span'); state.className = 'state';
    const bar = document.createElement('progress'); bar.max = 1; bar.hidden = true;
    side.append(state, bar);
    const btn = document.createElement('button'); btn.type = 'button'; btn.className = 'act'; btn.hidden = true;
    li.append(n, side, btn); list.append(li);
    const r = {
      say(text, cls) { state.textContent = text; state.className = 'state' + (cls ? ' ' + cls : ''); },
      bar(frac) {                                // a number fills it; null is "working, no measure"
        bar.hidden = false;
        if (frac === null) bar.removeAttribute('value'); else bar.value = Math.min(1, Math.max(0, frac));
      },
      nobar() { bar.hidden = true; },
      tint(cls) { bar.className = cls || ''; },
      act(label, fn) { btn.textContent = label; btn.hidden = false; btn.disabled = false; btn.onclick = fn; },
      noact() { btn.hidden = true; btn.onclick = null; },
      busy() { btn.disabled = true; },
      outcome() {                                 // how the row ended: kept, failed or cancelled
        if (state.className.includes('done')) return 'kept';
        if (state.className.includes('failed')) return 'failed';
        return state.textContent === 'cancelled' ? 'cancelled' : 'other';
      },
    };
    r.say('waiting');
    return r;
  }

  function removable(r, name, path) {
    r.act('Remove', async () => {
      const shown = String(name).replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/g, ' ').slice(0, 200);
      if (!confirm(`Take "${shown}" out of this folder?`)) return;
      r.busy(); r.say('removing…');
      try {
        const res = await fetch(base + '/files/delete', {method: 'POST',
          headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path})});
        const j = await res.json().catch(() => ({}));
        if (res.ok) { r.noact(); r.say('removed'); return; }
        r.say(j.detail || 'could not remove it', 'failed'); removable(r, name, path);
      } catch (e) { r.say('could not reach the drive — try again', 'failed'); removable(r, name, path); }
    });
  }

  // one chunk by XHR: fetch cannot report upload progress
  function put(job, uri, blob, range, onSent) {
    return new Promise((ok, no) => {
      const x = new XMLHttpRequest(); job.xhrs.add(x);
      const end = (fn, v) => { job.xhrs.delete(x); fn(v); };
      x.open('PUT', uri);
      x.timeout = 10 * 60 * 1000;                 // a stalled PUT gives its slot back and is retried
      if (range) x.setRequestHeader('Content-Range', range);
      x.upload.onprogress = (e) => onSent(e.loaded);
      x.onload = () => end(ok, {status: x.status, range: x.getResponseHeader('Range')});
      x.onerror = () => end(no, new Error('network'));
      x.ontimeout = () => end(no, new Error('timeout'));
      x.onabort = () => end(no, new Error('cancelled'));
      x.send(blob);
    });
  }

  async function held(uri, size) {               // how many bytes the session already holds
    const r = await fetch(uri, {method: 'PUT', headers: {'Content-Range': `bytes */${size}`}});
    if (r.status === 200 || r.status === 201) return size;
    const range = r.headers.get('Range');
    return range ? Number(range.split('-')[1]) + 1 : 0;
  }

  // one session, sent in CHUNK steps, each step holding a stream slot; true once it holds every byte.
  // `blob` is the whole file, or one piece of it: the session was opened for exactly its size.
  async function sendTo(job, uri, blob, r, onSent) {
    let offset = 0, tries = 0;
    const stopped = () => job.cancelled || job.failed;
    while (offset < blob.size || blob.size === 0) {
      await slot();
      try {
        if (stopped()) return false;              // cancelled, or a sibling piece gave up, while waiting
        const end = Math.min(offset + CHUNK, blob.size);
        const from = offset;
        const bytes = await readWhole(blob.slice(from, end));
        if (stopped()) return false;
        const out = await put(job, uri, bytes,
          blob.size ? `bytes ${from}-${end - 1}/${blob.size}` : null, (n) => onSent(from + n));
        if (out.status === 308) offset = out.range ? Number(out.range.split('-')[1]) + 1 : 0;
        else if (out.status >= 200 && out.status < 300) { offset = blob.size; onSent(offset); if (blob.size === 0) break; }
        else throw new Error(String(out.status));
        tries = 0; onSent(offset);
      } catch (e) {
        if (stopped()) return false;
        if (++tries > 6) {                        // this piece cannot get through: its siblings stop too
          job.failed = true;
          for (const x of [...job.xhrs]) x.abort();
          return false;
        }
        r.say(`connection dropped — retrying (${tries} of 6)`);
        unslot();                                 // a pause holds no slot: the others keep the line busy
        try {
          await wait(1000 * tries);
          if (stopped()) return false;            // cancelled during the pause: never resume the send
          offset = await held(uri, blob.size).catch(() => offset);
        } finally { await slot(); }
      } finally { unslot(); }
    }
    return true;
  }

  // `sent()` is called once the bytes are all sent (or the send has ended): the file pool hands its place
  // to the next file then, rather than waiting out the archiving, which the drive does one file at a time
  async function send(file, r, rel, sent = () => {}) {
    try { return await sending(file, r, rel, sent); } finally { sent(); }
  }

  async function sending(file, r, rel, sentDone) {
    const job = {cancelled: false, failed: false, xhrs: new Set(), upload: null};
    r.act('Cancel', async () => {
      job.cancelled = true; r.busy();
      for (const x of [...job.xhrs]) x.abort();
      let ok = true, why = '';
      if (job.upload) {
        try {
          const c = await fetch(`${base}/uploads/${job.upload}/cancel`, {method: 'POST'});
          ok = c.ok; if (!ok) why = ((await c.json().catch(() => ({}))).detail || '');
        } catch (e) { ok = false; }
      }
      r.noact(); r.nobar();
      if (ok) { r.say('cancelled'); if (job.upload) unsaved.drop(job.upload); }
      else r.say(why || 'the drive could not stop it — reload the page and try again', 'failed');
    });
    if (maxFile && file.size > maxFile) { r.noact(); r.say('too large for this link', 'failed'); return; }
    if (types.length && !types.includes(extOf(file.name))) {
      r.noact(); r.say(extOf(file.name) ? `.${extOf(file.name)} files are not taken by this link`
                                        : 'no file extension — rename it with its extension, then send it', 'failed');
      return;
    }
    let res = await fetch(base + '/uploads', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({filename: file.name, size: file.size, mime: file.type || 'application/octet-stream',
                            pieces: file.size >= PIECE_FROM ? PIECES : undefined,
                            relpath: rel && rel.includes('/') ? rel : undefined})});
    let j = await res.json().catch(() => ({}));
    if (job.cancelled) {
      if (res.ok) fetch(`${base}/uploads/${j.upload}/cancel`, {method: 'POST'}).catch(() => {});
      return;
    }
    if (!res.ok) { r.noact(); r.say(j.detail || 'refused', 'failed'); return; }
    const {upload, dest} = j;
    job.upload = upload;
    // the drive says where each piece starts and how long it is; one piece is the whole file
    const pieces = j.pieces || [{session_uri: j.session_uri, start: 0, size: file.size}];
    const sent = pieces.map(() => 0);
    const t0 = Date.now();
    const show = () => {
      if (!file.size) return;
      const got = sent.reduce((a, b) => a + b, 0);
      const secs = (Date.now() - t0) / 1000, rate = got / Math.max(secs, 0.001);
      r.bar(got / file.size);
      r.say(`sending${pieces.length > 1 ? ` in ${pieces.length} pieces` : ''} · ${fmt(got)} of ${fmt(file.size)}`
        + (secs > 2 && got < file.size && rate > 0 ? ` · ${fmt(rate)}/s · ${eta((file.size - got) / rate)} left` : ''));
    };
    r.bar(0); show();
    const all = await Promise.all(pieces.map((p, i) =>
      sendTo(job, p.session_uri, file.slice(p.start, p.start + p.size), r, (n) => { sent[i] = n; show(); })));
    if (job.cancelled) return;
    if (all.includes(false)) {
      // end what was opened: unfinished sessions and the share of the link's ceiling they were holding
      fetch(`${base}/uploads/${upload}/cancel`, {method: 'POST'}).catch(() => {});
      r.noact(); r.say('the connection kept failing — try again', 'failed'); return;
    }
    if (job.cancelled) return;
    sentDone();
    r.noact();                                    // from here the drive owns it: removed once kept, never cancelled
    unsaved.add({upload, dest, name: file.name, size: file.size});   // all sent: a reload can resume the save
    await saveIt(r, file, upload, dest);
  }

  // asks the drive to save an upload it holds, and follows it to kept or failed. A failure the drive marks
  // `resumable` (it still holds the upload) offers "Resume saving", which runs this again: no re-sending.
  // `resumed`: a press of Resume saving. If the drive no longer holds the file then, say so plainly.
  async function saveIt(r, file, upload, dest, resumed) {
    const GONE = 'failed — the drive no longer has this file: try uploading it again';
    const offer = () => r.act('Resume saving', () => { r.noact(); r.say('resuming the save'); saveIt(r, file, upload, dest, true); });
    // true / false: whether THIS file (path and size) is among what the link brought; null: could not tell
    const kept = () => fetch(base + '/files').then((x) => { if (!x.ok) throw new Error(x.status); return x.json(); })
      .then((have) => (have.files || []).some((f) => f.path === dest && (typeof f.size !== 'number' || f.size === file.size)))
      .catch(() => null);
    // how a failure ends the row. `status` is the HTTP answer to "complete" (0: a finished job's own outcome).
    // The remembered upload is forgotten only on a clear outcome; a passing 5xx keeps it resumable.
    const failed = async (status, j) => {
      r.nobar();
      // held for a safety check: final, and nothing to resend or resume — the keeper decides
      if (j && j.held) { r.say(j.detail || 'held for a safety check', 'failed'); unsaved.drop(upload); return; }
      if (status === 400 || status === 409 || (!status && !j.resumable)) {
        const k = await kept();
        if (k) { r.say('kept', 'done'); unsaved.drop(upload); removable(r, file.name, dest); return; }
        if (k === null) { r.say('could not check with the drive — press Resume saving to try again', 'failed'); offer(); return; }
      }
      if (status === 400 || status === 409) { r.say(resumed ? GONE : (j.detail || 'failed'), 'failed'); unsaved.drop(upload); return; }
      if (status === 401 || status === 403 || status === 404) { r.say(j.detail || 'this link no longer works', 'failed'); unsaved.drop(upload); return; }
      if (status) { r.say('the drive could not be reached — press Resume saving to try again', 'failed'); offer(); return; }
      r.say(j.detail || 'failed', 'failed');
      if (j.resumable) offer(); else unsaved.drop(upload);
    };
    r.noact();
    r.bar(null);
    r.say('arrived · asking the drive to seal it · you can close this page');
    const a0 = Date.now();
    let misses = 0;
    let seal0 = null;                             // [when, bytes] the first time this page saw it sealing
    const archiving = (j) => {                    // what the drive says it is doing with the file
      if (j.state !== 'ingesting') return;
      const size = j.size || file.size;
      if (j.phase === 'queued') {
        r.tint(''); r.bar(null);
        r.say((j.ahead ? `arrived · waiting to be sealed · ${j.ahead} of your files ahead`
          : j.busy ? 'arrived · waiting its turn to be sealed' : 'arrived · sealing starts next')
          + ' · you can close this page');
      } else if (j.phase === 'checking') {
        r.tint(''); r.bar(null); r.say('arrived · checking it before sealing');
      } else if (j.phase === 'sealing') {
        const done = j.sealed || 0, now = Date.now();
        if (!seal0) seal0 = [now, done];
        const secs = (now - seal0[0]) / 1000, rate = (done - seal0[1]) / Math.max(secs, 0.001);
        r.tint('seal'); r.bar(size ? done / size : null);
        r.say(`sealing · ${fmt(done)} of ${fmt(size)}` + (secs > 4 && rate > 0 && done < size
          ? ` · ${fmt(rate)}/s · ${eta((size - done) / rate)} left` : '') + ' · you can close this page', 'sealing');
      } else if (j.phase === 'recording') {
        r.tint('seal'); r.bar(1); r.say('sealed · recording it in the archive', 'sealing');
      } else if (Date.now() - a0 > LONG) {
        r.say('still saving — large files take a while; you can close this page, the drive carries on');
      }
    };
    const res = await fetch(`${base}/uploads/${upload}/complete`, {method: 'POST'}).catch(() => null);
    let j = res ? await res.json().catch(() => ({})) : {state: 'ingesting'};
    if (res && !res.ok && res.status !== 202) { await failed(res.status, j); return; }
    archiving(j);
    while (j.state === 'ingesting' || j.state === 'waiting') {
      await wait(2000);
      try {
        j = await (await fetch(`${base}/uploads/${upload}`)).json(); misses = 0;
        archiving(j);
        if (j.state === 'waiting') {              // the drive never heard "complete" (a lost request): say it again
          const again = await fetch(`${base}/uploads/${upload}/complete`, {method: 'POST'});
          j = await again.json().catch(() => ({state: 'waiting'}));
          if (!again.ok && again.status !== 202) {
            // the drive may have restarted after keeping it: `failed` checks the list of what this link brought
            await failed(again.status, j); return;
          }
        }
      }
      catch (e) { if (++misses > 10) { r.nobar(); r.say('lost touch with the drive — reload the page to check', 'failed'); return; } }
    }
    r.nobar();
    if (j.state === 'done') {
      const took = Math.round((Date.now() - a0) / 1000);
      r.say(`kept · sealed in the archive${took > 5 ? ` · ${eta(took)} after it arrived` : ''}`, 'done');
      unsaved.drop(upload);
      removable(r, file.name, j.path || dest);
    }
    else await failed(0, j);
  }

  async function already() {                     // what this link brought before this visit
    try {
      const res = await fetch(base + '/files');
      if (!res.ok) return;
      const {files} = await res.json();
      const kept = new Set((files || []).map((f) => f.path));
      for (const h of unsaved.all()) {              // sent from this browser, not kept: the drive may still hold it
        if (kept.has(h.dest)) { unsaved.drop(h.upload); continue; }
        hereH.hidden = false;
        const r = row(here, h.name);
        const resume = () => saveIt(r, {name: h.name, size: h.size}, h.upload, h.dest, true);
        const now = await fetch(`${base}/uploads/${h.upload}`, {signal: AbortSignal.timeout(10000)})
          .then((x) => x.json()).catch(() => ({}));
        if (now.state === 'ingesting') { resume(); continue; }     // still being saved: follow it
        r.say('sent but not saved yet', 'failed');
        r.act('Resume saving', () => { r.noact(); r.say('resuming the save'); resume(); });
      }
      if (!files || !files.length) return;
      hereH.hidden = false;
      for (const f of files) {
        const r = row(here, f.name);
        r.say(typeof f.size === 'number' ? fmt(f.size) : 'kept');
        removable(r, f.name, f.path);
      }
    } catch (e) { /* the list is a convenience; sending works without it */ }
  }

  // hidden files and folders (.git, .DS_Store, .env) are never sent: the drive refuses them in a folder anyway
  const isHidden = (rel) => rel.split('/').some((seg) => seg.startsWith('.'));

  // a dropped folder arrives as an entry tree: walk it into [{f, rel}] with each file's path inside the drop
  const fileOf = (entry) => new Promise((ok, no) => entry.file(ok, no));
  const batchOf = (reader) => new Promise((ok, no) => reader.readEntries(ok, no));
  async function walk(entry, prefix, out) {
    if (entry.isFile) { out.push({f: await fileOf(entry), rel: prefix + entry.name}); return; }
    if (!entry.isDirectory) return;
    const reader = entry.createReader();
    for (;;) {                                    // readEntries answers in batches until it answers none
      const kids = await batchOf(reader);
      if (!kids.length) break;
      for (const k of kids) await walk(k, prefix + entry.name + '/', out);
    }
  }

  let line = Promise.resolve();                   // one batch at a time, in the order they were given
  function take(items) {
    const kept = items.filter((it) => !isHidden(it.rel));
    const hiddenCount = items.length - kept.length;
    if (!kept.length && !hiddenCount) return;
    let head = null;
    if (kept.length > 1 || hiddenCount) {          // a batch header keeps count for a folder or many files
      const tops = new Set(kept.map((it) => it.rel.includes('/') ? it.rel.split('/')[0] + '/' : null).filter(Boolean));
      head = row(queue, (tops.size ? [...tops].join(', ') + ' · ' : '') + `${kept.length} file(s)`);
      head.say(hiddenCount ? `waiting · ${hiddenCount} hidden file(s) skipped` : 'waiting');
    }
    // every row is up at once; a file still waiting its turn can be cancelled before it starts
    const rows = kept.map((it) => {
      const item = {...it, r: row(queue, it.rel), skipped: false};
      item.r.act('Cancel', () => { item.skipped = true; item.r.noact(); item.r.say('cancelled'); });
      return item;
    });
    line = line.then(async () => {
      const tally = {kept: 0, failed: 0, cancelled: 0};
      const show = (now) => head && head.say(
        `${tally.kept} of ${rows.length} kept` + (tally.failed ? ` · ${tally.failed} failed` : '')
        + (tally.cancelled ? ` · ${tally.cancelled} cancelled` : '') + (now ? ` · ${now}` : '')
        + (hiddenCount ? ` · ${hiddenCount} hidden skipped` : ''),
        tally.failed ? 'failed' : (tally.kept === rows.length ? 'done' : ''));
      let next = 0, going = 0;
      const ends = [];                            // every file's whole course, archiving included
      const settle = (item) => {
        const o = item.r.outcome();
        if (o in tally) tally[o] += 1;
        show(going ? `sending ${going}` : '');
      };
      const one = async () => {                   // FILES of these SEND side by side, each taking the next row
        while (next < rows.length) {
          const item = rows[next++];
          if (item.skipped) { settle(item); continue; }
          going += 1; show(`sending ${going}`);
          let release;
          const sentP = new Promise((ok) => { release = ok; });
          let freed = false;
          const free = () => { if (!freed) { freed = true; going -= 1; release(); } };
          ends.push(send(item.f, item.r, item.rel, free)
            .catch(() => { item.r.noact(); item.r.nobar(); item.r.say('could not reach the drive — send it again', 'failed'); })
            .finally(() => { free(); settle(item); }));
          await sentP;                            // its bytes are sent: the next file may start
        }
      };
      await Promise.all(Array.from({length: Math.min(FILES, rows.length)}, one));
      await Promise.all(ends);
    });
  }

  for (const b of document.querySelectorAll('button.pick')) {
    b.addEventListener('click', () => document.getElementById(b.dataset.for).click());
  }
  pickFiles.addEventListener('change', () => {
    take([...pickFiles.files].map((f) => ({f, rel: f.name}))); pickFiles.value = '';
  });
  pickFolder.addEventListener('change', () => {
    take([...pickFolder.files].map((f) => ({f, rel: f.webkitRelativePath || f.name}))); pickFolder.value = '';
  });
  drop.addEventListener('dragover', (e) => { e.preventDefault(); drop.classList.add('over'); });
  drop.addEventListener('dragleave', () => drop.classList.remove('over'));
  drop.addEventListener('drop', async (e) => {
    e.preventDefault(); drop.classList.remove('over');
    // the entries must be taken now: the drop's item list is emptied once this handler yields
    const entries = [...(e.dataTransfer.items || [])].map((it) => it.webkitGetAsEntry && it.webkitGetAsEntry())
      .filter(Boolean);
    if (!entries.length) { take([...e.dataTransfer.files].map((f) => ({f, rel: f.name}))); return; }
    const items = [];
    try { for (const en of entries) await walk(en, '', items); }
    catch (err) { const n = row(queue, 'that drop'); n.say('could not read the dropped folder — choose it with the button', 'failed'); return; }
    take(items);
  });
  already();
})();
"""


@functools.lru_cache(maxsize=None)
def _tokens() -> str:
    """mnem's design tokens, copied verbatim from mnem-cloud (the file's header says from which commit)."""
    import os
    with open(os.path.join(os.path.dirname(__file__), "static", "tokens.css"), encoding="utf-8") as f:
        return f.read()


def static(name: str) -> Optional[tuple]:
    if name == "drop.js":
        return SCRIPT, "text/javascript"
    if name == "view.js":
        return VIEW_SCRIPT, "text/javascript"
    if name == "list.js":
        return LIST_SCRIPT, "text/javascript"
    if name == "drive.css":
        return STYLE, "text/css"
    if name == "tokens.css":
        return _tokens(), "text/css"
    if name == "front.css":
        from .front import FRONT_CSS
        return FRONT_CSS, "text/css"
    return None
