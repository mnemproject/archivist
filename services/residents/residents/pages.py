"""The portal's pages: plain HTML, one stylesheet and one script (the sign-in page's proof of work, `pow.SCRIPT`)
served by the portal itself; the content security policy forbids every other source. Everything interpolated is escaped. The look follows the mnembyte drive's
(`services/mnembyte/mnembyte/pages.py`)."""
from __future__ import annotations

import hashlib
import html
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Union

# connect-src 'self': the job page's own scripts read the subject's tracks and save / submit with fetch() to this
# origin; without it `default-src 'none'` blocks every one of those calls (R5b shipped with that gap: unit tests
# cannot see a CSP, only a browser can). media-src 'self' (R5d): the job's video and its `<track>` subtitles, both
# served by this portal. Same origin only: nothing on a page may reach another host.
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self'; "
       "connect-src 'self'; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")


def headers() -> dict:
    return {"Content-Security-Policy": CSP, "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY"}


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


@dataclass(frozen=True)
class Place:
    """The place a page belongs to (R5c): the tenant's name, the portal's domain, and its logo's CID when the
    custodian has given one. `str(place)` is the name, so the pages' words read the same with a Place or a bare
    name (a bare name is a place with no domain and no logo)."""
    name: str
    domain: str = ""
    logo_cid: str = ""

    def __str__(self) -> str:
        return self.name


def as_place(tenant: Union[str, Place]) -> Place:
    return tenant if isinstance(tenant, Place) else Place(str(tenant))


STYLE = """
*{box-sizing:border-box}[hidden]{display:none!important}html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.6 var(--font-body);overflow-wrap:break-word}
::selection{background:var(--selection-bg)}
img{max-width:100%}
main{max-width:38rem;margin:0 auto;padding:2rem 1.25rem 3.5rem}main.wide{max-width:72rem}
h1{font-family:var(--font-display);font-size:1.7rem;line-height:1.2;margin:.5rem 0 1rem;
padding-bottom:.6rem;border-bottom:2px solid var(--rule)}
h2{font-family:var(--font-display);font-size:1.1rem;margin:2.25rem 0 .75rem;padding-bottom:.3rem;
border-bottom:1px solid var(--line)}
p{margin:0 0 1rem}
.voice,.prose,p.muted,.empty{font-family:var(--font-serif);font-size:1.1rem;line-height:1.7;color:var(--ink-muted)}
.voice{color:var(--ink);font-size:1.2rem}
.empty{padding:1.5rem 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.muted{color:var(--ink-muted)}p.warn,.warn{color:var(--critical);font-family:var(--font-body);font-size:1rem}
form{display:flex;flex-direction:column;gap:.5rem;margin:1.75rem 0;width:100%}
label{display:block;font-size:.95rem;font-weight:600;color:var(--ink);margin-top:.75rem}
.hint{font-family:var(--font-serif);font-size:.98rem;color:var(--ink-muted);margin:0}
input,textarea{display:block;width:100%;max-width:100%;font:inherit;font-size:max(16px,1rem);min-height:48px;
padding:.7rem .8rem;border:1px solid var(--line-strong);border-radius:var(--radius);background:var(--paper-raised);
color:var(--ink);box-shadow:var(--shadow-card)}
textarea{min-height:7rem;resize:vertical}
input:focus,textarea:focus,a:focus-visible,button:focus-visible{outline:2px solid var(--focus-ring-color);
outline-offset:2px}
input[name=code]{font-family:var(--font-mono);font-size:1.4rem;letter-spacing:.3em;text-align:center}
button{font:inherit;font-weight:600;min-height:48px;padding:.65rem 1.25rem;border:1px solid var(--accent);
border-radius:var(--radius);background:var(--accent);color:var(--accent-ink);cursor:pointer;width:100%;
margin-top:.5rem;box-shadow:var(--shadow-card);transition:background var(--t-fast)}
button:hover{background:var(--accent-deep);border-color:var(--accent-deep)}button:disabled{opacity:.55}
a{color:var(--accent);text-underline-offset:.15em}a:hover{color:var(--accent-deep)}
ul{padding-left:1.2rem}li{margin:.3rem 0}
.site{background:var(--paper);border-bottom:2px solid var(--rule)}
.site-in{max-width:72rem;margin:0 auto;padding:.85rem 1.25rem;display:flex;flex-wrap:wrap;gap:.5rem 1rem;
align-items:center;justify-content:space-between}
.place{display:flex;align-items:center;min-height:48px;min-width:0;max-width:100%;color:var(--ink);text-decoration:none}
.place:hover{color:var(--ink)}
.place-logo{display:block;height:auto;width:auto;max-height:3rem;max-width:min(14rem,100%)}
.wordmark{flex-direction:column;align-items:flex-start;justify-content:center;line-height:1.15}
.place-name{font-family:var(--font-display);font-weight:700;font-size:1.3rem;letter-spacing:-.01em;
overflow-wrap:anywhere}
.place-domain{font-family:var(--font-mono);font-size:.78rem;color:var(--ink-muted);overflow-wrap:anywhere}
.who{margin-left:auto;font-family:var(--font-mono);font-size:.85rem;color:var(--ink-muted);overflow-wrap:anywhere;
min-width:0}
.site form{margin:0;width:auto;flex-direction:row}
.site button{width:auto;min-height:44px;margin:0;padding:.4rem .9rem;background:transparent;color:var(--accent)}
.site button:hover{background:var(--accent-wash)}
footer{max-width:38rem;margin:0 auto;padding:1.5rem 1.25rem 2.5rem;border-top:1px solid var(--line);
color:var(--ink-faint);font-size:.85rem}
#pow-status{min-height:1.5em;margin:0}
ol.jobs{list-style:none;padding:0;margin:0;border-top:1px solid var(--rule)}
ol.jobs li{border-bottom:1px solid var(--line);margin:0}
ol.jobs a.job{display:block;padding:1.1rem .25rem;min-height:48px;text-decoration:none;color:var(--ink)}
ol.jobs a.job:hover{background:var(--bg-hover)}
.job-title{font-weight:600;font-size:1.05rem}.waits{color:var(--accent);font-size:.95rem;font-weight:600}
.tag{color:var(--ink-faint);font-size:.85rem}.id{font-family:var(--font-mono)}
.back{display:inline-flex;align-items:center;min-height:44px}
.verdicts{display:flex;flex-direction:column;gap:.5rem}
.verdicts button[value=changes],.verdicts button[value=return]{background:transparent;color:var(--accent)}
#job{--bg:var(--paper);--fg:var(--ink);--muted:var(--ink-muted);--sr-unclear:var(--warn-wash);
--sr-current:var(--accent-wash);--sr-bad:var(--critical)}
#job .sr{font-family:var(--font-body)}
#job .sr-btn,#job .sr-edit,#job .sr-video,#job .sr-suggest,#job .sr-refusal{border-radius:var(--radius)}
#job .sr-btn{min-height:44px;padding:.4rem .8rem}
#job .sr-bar{flex-wrap:wrap;gap:.4rem}
#job .sr-bar .sr-counts,#job .sr-bar .sr-status{flex:1 0 100%}#job .sr-bar .sr-status:empty{display:none}
#job .sr-bar .sr-btn{width:auto;margin:0;flex:1 1 0;min-width:0;padding:.35rem .4rem;font-size:.9rem;line-height:1.2}
.watch video{display:block;width:100%;max-width:100%;max-height:70vh;background:var(--ink);margin:0 0 .5rem}
#job.has-video .sr-stage .sr-note{display:none}
#thread form{margin-top:1rem}
ol.replies{list-style:none;padding:0;margin:0;border-top:1px solid var(--rule)}
ol.replies>li{border-bottom:1px solid var(--line);margin:0;padding:.9rem .25rem}
.reply-who{font-size:.85rem;color:var(--ink-muted);margin:0 0 .3rem}.reply-who .mine{color:var(--accent);font-weight:600}
.reply-text{white-space:pre-wrap;margin:0 0 .5rem}
.pics{display:flex;flex-wrap:wrap;gap:.5rem;margin:.25rem 0 0}
.pics a{display:block;min-width:48px;min-height:48px;border:1px solid var(--line)}
.pics img{display:block;width:6rem;height:6rem;object-fit:cover}
#thread-chosen{margin:.25rem 0 0;font-size:.95rem}
input[type=file]{min-height:48px;padding:.6rem}
@media (min-width:40rem){button{width:auto;align-self:flex-start}form{max-width:28rem}#thread form{max-width:40rem}
#review-form,#submit-form{max-width:40rem}.verdicts{flex-direction:row;flex-wrap:wrap}main{padding-top:2.5rem}}
"""
STYLE_URL = "/static/residents.css?v=" + hashlib.sha256(STYLE.encode()).hexdigest()[:12]
#: mnem's design tokens, copied verbatim from mnem-cloud (the file's own header says from where and when);
#: residents.css draws ONLY from these variables
TOKENS = (Path(__file__).resolve().parent / "static" / "tokens.css").read_text(encoding="utf-8")
TOKENS_URL = "/static/tokens.css?v=" + hashlib.sha256(TOKENS.encode()).hexdigest()[:12]


def _script_url() -> str:
    from .pow import SCRIPT
    return "/static/pow.js?v=" + hashlib.sha256(SCRIPT.encode()).hexdigest()[:12]


def site_header(tenant: Union[str, Place], signed_in: str = "") -> str:
    """The page header names the PLACE (R5c): the custodian's logo, with the tenant's name as its alt text, when one
    is set; otherwise the tenant's name as a wordmark (`--font-display`) over the portal's domain (`--font-mono`).
    The logo is the portal's own `/logo` (CSP `img-src 'self'`), versioned by its CID so a new one shows at once."""
    place = as_place(tenant)
    who = ""
    if signed_in:
        who = (f'<span class="who">{_e(signed_in)}</span>'
               f'<form method="post" action="/signout"><button type="submit">Sign out</button></form>')
    if place.logo_cid:
        mark = (f'<a class="place" href="/"><img class="place-logo" src="/logo?v={_e(place.logo_cid)}" '
                f'alt="{_e(place.name)}"></a>')
    else:
        domain = f'<span class="place-domain">{_e(place.domain)}</span>' if place.domain else ""
        mark = (f'<a class="place wordmark" href="/"><span class="place-name">{_e(place.name)}</span>'
                f'{domain}</a>')
    return f'<header class="site"><div class="site-in">{mark}{who}</div></header>'


def _shell(title: str, tenant: str, body: str, *, signed_in: str = "") -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="color-scheme" content="light dark">'
            f'<meta name="referrer" content="no-referrer"><title>{_e(title)}</title>'
            f'<link rel="stylesheet" href="{TOKENS_URL}"><link rel="stylesheet" href="{STYLE_URL}"></head><body>{site_header(tenant, signed_in)}{body}'
            f'<footer>{_e(as_place(tenant).name)} · residents</footer></body></html>')


def _next_input(next_path: str) -> str:
    return f'<input type="hidden" name="next" value="{_e(next_path)}">' if next_path else ""


def signin(tenant: str, *, note: str = "", pow: dict | None = None, next_path: str = "") -> str:
    """The sign-in form. With `pow` (a `Pow.challenge()`), it carries the challenge and the script that solves it;
    without JavaScript the check cannot finish, and the page says so."""
    n = f'<p class="warn">{_e(note)}</p>' if note else ""
    work, script, attr = "", "", ""
    if pow:
        attr = f' data-pow-max="{int(pow["max_number"])}"'
        work = (f'<input type="hidden" name="pow_salt" value="{_e(pow["salt"])}">'
                f'<input type="hidden" name="pow_challenge" value="{_e(pow["challenge"])}">'
                f'<input type="hidden" name="pow_signature" value="{_e(pow["signature"])}">'
                f'<input type="hidden" name="pow_number" value="">'
                f'<p id="pow-status" class="muted" aria-live="polite"></p>'
                f'<noscript><p class="warn">Signing in needs JavaScript for a quick browser check.</p></noscript>')
        script = f'<script src="{_script_url()}" defer></script>'
    return _shell(f"Sign in · {tenant}", tenant,
                  f'<main><h1>Sign in</h1><p class="voice">Welcome to {_e(tenant)}.</p>'
                  f'<p class="muted">Give us the address you were invited with, and we will email you a '
                  f'six-digit code. No password to remember.</p>{n}'
                  f'<form id="signin" method="post" action="/signin/code"{attr}><label for="email">Email</label>'
                  f'<input id="email" name="email" type="email" inputmode="email" autocomplete="email" '
                  f'autocapitalize="none" autocorrect="off" spellcheck="false" enterkeyhint="send" required>{work}'
                  f'{_next_input(next_path)}'
                  f'<button type="submit">Send me a code</button></form></main>{script}')


def enter_code(tenant: str, email: str, *, note: str = "", next_path: str = "") -> str:
    n = f'<p class="warn">{_e(note)}</p>' if note else ""
    return _shell(f"Enter your code · {tenant}", tenant,
                  f'<main><h1>Check your email</h1>'
                  f'<p class="muted">If that address belongs to a resident of {_e(tenant)}, a code is on its way '
                  f'to <span class="id">{_e(email)}</span>. It lasts ten minutes and works once.</p>{n}'
                  f'<form method="post" action="/signin/verify"><input type="hidden" name="email" value="{_e(email)}">'
                  f'{_next_input(next_path)}'
                  f'<label for="code">Code</label><input id="code" name="code" inputmode="numeric" '
                  f'autocomplete="one-time-code" pattern="[0-9]{{6}}" maxlength="6" enterkeyhint="go" required>'
                  f'<button type="submit">Sign in</button></form>'
                  f'<p><a href="/">Use a different address</a></p></main>')


def home(tenant: str, email: str, rights: Iterable[str], *, jobs: bool = False) -> str:
    rs = sorted(rights)
    can = "".join(f"<li>{_e(r.replace('_', ' '))}</li>" for r in rs) or "<li>your own work</li>"
    more = ('<p><a href="/jobs">Your jobs</a> — what waits on you first.</p>' if jobs else
            '<p class="empty">Your jobs, reviews and invoices will appear here.</p>')
    return _shell(f"{tenant} · residents", tenant,
                  f'<main><h1>Welcome</h1><p class="voice">Good to have you here at {_e(tenant)}.</p>'
                  f'<p class="muted">Signed in as {_e(email)}.</p>'
                  f'<h2>You can</h2><ul>{can}</ul>{more}</main>',
                  signed_in=email)


def refusal(tenant: str, detail: str) -> str:
    return _shell(f"Not here · {tenant}", tenant,
                  f'<main><h1>Not here</h1><p class="prose">{_e(detail)}</p><p><a href="/">Sign in</a></p></main>')


#: what an error page says, in the portal's own voice, for a status with no page of its own
ERROR_TEXT = {401: ("Sign in first", "This page is for residents. Sign in, and it will be here for you."),
              403: ("Not for you", "This page belongs to someone else's work."),
              404: ("Not here", "There is nothing at this address. It may have moved, or the link may be old."),
              405: ("Not here", "There is nothing at this address."),
              413: ("Too large", "That was larger than this place can take."),
              503: ("Not just now", "This place cannot answer just now. Please try again in a minute.")}


def error_page(tenant: str, status: int, detail: str = "", email: str = "") -> str:
    """Any error a person's browser lands on (a link to a page they cannot open, a mistyped address): the same
    header, the same voice, and a way back."""
    title, text = ERROR_TEXT.get(status, ("Something went wrong", "That did not work. Please try again."))
    said = (detail or "").strip()
    more = (f'<p class="muted">{_e(said)}</p>'
            if said and said.lower() not in (title.lower(), "not found", "method not allowed") else "")
    back = '<p><a href="/">Sign in</a></p>' if status == 401 else '<p><a href="/">Go home</a></p>'
    return _shell(f"{title} · {tenant}", tenant,
                  f'<main><h1>{_e(title)}</h1><p class="prose">{_e(text)}</p>{more}{back}</main>', signed_in=email)


# ---- the job pages (R5b) ------------------------------------------------------------------------------------------
#: the scripts and stylesheet the job page loads — the portal's own files, served at versioned URLs (`script-src
#: 'self'`, no inline script)
STATIC_DIR = Path(__file__).resolve().parent / "static"
ASSETS = {name: (STATIC_DIR / name).read_bytes()  # ship-closure: optional (the four static files named in the literal tuple below, in this package)
          for name in ("subtitle_review.js", "subtitle_review.css", "job.js", "thread.js")}


def asset_url(name: str) -> str:
    return f"/static/{name}?v=" + hashlib.sha256(ASSETS[name]).hexdigest()[:12]


STATUS_TEXT = {"awaiting_book": "waiting for its book", "awaiting_copy": "waiting for its files",
               "assigned": "assigned", "in_progress": "in progress", "submitted": "submitted",
               "changes_requested": "changes requested", "approved": "approved", "accepted": "accepted back",
               "withdrawn": "withdrawn"}


def jobs_inbox(tenant: str, email: str, rows: list) -> str:
    """The inbox by jobs: `rows` = [{job_id, title, status, roles, waiting}], what waits on the resident first."""
    items = []
    for r in rows:
        waits = f'<div class="waits">Waiting on you: {_e(r["waiting"])}</div>' if r["waiting"] else ""
        items.append(f'<li><a class="job" href="/jobs/{_e(r["job_id"])}"><div class="job-title">{_e(r["title"])}'
                     f'</div>{waits}<div class="tag">{_e(STATUS_TEXT.get(r["status"], r["status"]))} · '
                     f'{_e(", ".join(sorted(r["roles"])))}</div></a></li>')
    body = f'<ol class="jobs">{"".join(items)}</ol>' if items else '<p class="empty">Nothing here yet. When a job is sent to you, it will wait for you here.</p>'
    return _shell(f"Your jobs · {tenant}", tenant, f'<main><h1>Your jobs</h1><p class="prose">What waits on you comes first.</p>{body}</main>', signed_in=email)


def watch_section(videos: list, video_tracks: list) -> str:
    """The job's own videos (R5d): a plain `<video controls playsinline>` each, with the job's subtitles as `<track>`s
    (same-origin `.vtt` files with their `srclang`; the first — English when there is one — on by default). The
    portal streams the video from the hands with byte ranges, so a phone can seek."""
    if not videos:
        return ""
    out = []
    for v in videos:
        tr = "".join(f'<track kind="subtitles" src="{_e(t["url"])}" srclang="{_e(t["srclang"])}" '
                     f'label="{_e(t.get("label") or t["srclang"])}"{" default" if i == 0 else ""}>'
                     for i, t in enumerate(video_tracks))
        out.append(f'<video controls playsinline preload="metadata" src="{_e(v["url"])}" '
                   f'aria-label="{_e(v["name"])}">{tr}</video>')
    return f'<section class="watch"><h2>Watch</h2>{"".join(out)}</section>'


def thread_section(job_id: str, can_post: bool) -> str:
    """The job's thread (R5d): the replies (drawn by thread.js with textContent only), and — for an assignee or a
    reviewer of an open job — a text box kind to a phone keyboard and a picture picker that offers the camera."""
    form = ""
    if can_post:
        form = ('<form id="thread-form" method="post" enctype="multipart/form-data" '
                f'action="/jobs/{_e(job_id)}/thread"><label for="thread-text">Your reply</label>'
                f'<textarea id="thread-text" name="text" maxlength="4000" rows="3" autocomplete="off" '
                'autocapitalize="sentences" enterkeyhint="send"></textarea>'
                '<label for="thread-pictures">Pictures <span class="hint">(up to 10)</span></label>'
                '<input id="thread-pictures" name="pictures" type="file" accept="image/*" multiple>'
                '<p id="thread-chosen" class="muted" aria-live="polite"></p>'
                '<button type="submit">Send</button></form>')
    else:
        form = '<p class="muted">You can read this thread; the job\'s assignees and reviewers write in it.</p>'
    return (f'<section id="thread" data-job-id="{_e(job_id)}" data-can-post="{"1" if can_post else "0"}">'
            f'<h2>Thread</h2><ol id="thread-replies" class="replies"></ol>'
            f'<p id="thread-status" class="muted" aria-live="polite">Loading the thread…</p>'
            f'<noscript><p class="warn">The thread needs JavaScript.</p></noscript>{form}</section>')


def job_page(tenant: str, email: str, *, job: dict, mode: str, tracks: list, round_n: int, start: bool,
             latest_reviews: list, note: str = "", videos: Optional[list] = None,
             video_tracks: Optional[list] = None, thread: Optional[dict] = None) -> str:
    """One job: its video (R5d), its subtitles in the R5 review screen (editable for the assignee doing the work,
    read-only for everyone else), with Submit (edit) or the verdicts (review), and its thread (R5d).
    `tracks` = [{name, lang, label, role, url}]; `videos` = [{name, url}]; `thread` = {can_post} or None."""
    subj = job.get("subject") or {}
    title = subj.get("title") or "A job"
    head = (f'<h1>{_e(title)}</h1><p class="tag">{_e(STATUS_TEXT.get(job.get("status"), job.get("status")))}'
            f' · due {_e(job.get("due") or "—")}</p>')
    if job.get("instructions"):
        head += f'<p class="prose">{_e(job["instructions"])}</p>'
    if latest_reviews:
        notes = []
        for rv in latest_reviews:
            lines = "".join(f'<li>line {_e(int(c.get("cue", 0)) + 1)} ({_e(c.get("lang"))}): {_e(c.get("comment"))}'
                            f'</li>' for c in rv.get("line_comments") or [])
            notes.append(f'<li>{_e(rv.get("verdict"))}: {_e(rv.get("notes") or "")}'
                         f'{"<ul>" + lines + "</ul>" if lines else ""}</li>')
        head += f'<h2>What the reviewers said</h2><ul>{"".join(notes)}</ul>'
    n = f'<p class="warn">{_e(note)}</p>' if note else ""
    attrs = (f' data-job-id="{_e(job["job_id"])}" data-mode="{_e(mode)}" data-round="{int(round_n)}"'
             f' data-start="{"1" if start else "0"}" data-tracks="{_e(json.dumps(tracks))}"')
    cls = ' class="has-video"' if videos else ""
    work = (f'<div id="job"{cls}{attrs}><p id="job-status" class="muted" aria-live="polite"></p>'
            f'<div id="review"></div></div>')
    if not tracks:
        work = '<p class="empty">This job has no pair of subtitle tracks to show yet.</p>'
    form = ""
    if mode == "edit" and tracks:
        form = ('<form id="submit-form" hidden><label for="notes">Notes for the reviewers</label>'
                '<textarea id="notes" name="notes" maxlength="2000" autocomplete="off" enterkeyhint="done"></textarea>'
                '<button type="submit">Submit</button></form>')
    elif mode == "review" and tracks:
        form = ('<form id="review-form"><label for="notes">Notes</label>'
                '<textarea id="notes" name="notes" maxlength="2000" autocomplete="off" enterkeyhint="done"></textarea>'
                '<label for="line_comments">Line notes, one per line: <em>line number: note</em> '
                '(a return needs at least one)</label>'
                '<textarea id="line_comments" name="line_comments" autocomplete="off" enterkeyhint="enter" placeholder="3: the name is Meena"></textarea><div class="verdicts">'
                '<button type="submit" name="verdict" value="approve">Approve</button>'
                '<button type="submit" name="verdict" value="changes">Ask for changes</button>'
                '<button type="submit" name="verdict" value="return">Return with line notes</button></div></form>')
    scripts = "" if not tracks else (f'<script src="{asset_url("subtitle_review.js")}" defer></script>'
                                     f'<script src="{asset_url("job.js")}" defer></script>')
    talk = ""
    if thread is not None:
        talk = thread_section(job["job_id"], bool(thread.get("can_post")))
        scripts += f'<script src="{asset_url("thread.js")}" defer></script>'
    watch = watch_section(videos or [], video_tracks or [])
    css = f'<link rel="stylesheet" href="{asset_url("subtitle_review.css")}">' if tracks else ""
    return _shell(f"{title} · {tenant}", tenant,
                  f'{css}<main class="wide"><p><a class="back" href="/jobs">← Your jobs</a></p>{head}{n}{watch}'
                  f'{work}{form}{talk}</main>{scripts}', signed_in=email)


def unavailable(tenant: str, detail: str, email: str = "") -> str:
    return _shell(f"Not just now · {tenant}", tenant,
                  f'<main><h1>Not just now</h1><p class="prose">{_e(detail)}</p></main>', signed_in=email)
