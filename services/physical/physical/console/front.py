"""The Archivist page's first two screens: Home and one deployment's checklist. HTML only; every value goes through `e()`.

Each screen is a list of named parts, `(name, html)`. The page is those parts one after another, and the JSON the page
polls is the same parts with a short fingerprint each, so front.js replaces only what changed and the words are written
in one place. Everything a person reads here is plain: commands and logs are inside Details.
"""
from __future__ import annotations

import hashlib
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import checklist as cl
from . import ideas
from .pages import _copy, e, link_session

SIGN_IN = "gcloud auth login --update-adc"      # the tools that use the application default sign-in follow it too

WORDS = {"not_installed": "Not installed", "waiting": "Waiting", "your_turn": "Your turn", "installing": "Installing",
         "running": "Running", "update_ready": "Update ready", "updating": "Updating",
         "needs_attention": "Needs attention", "paused": "Paused", "unknown": "Not known"}
CHAIN_WORDS = {"update_ready": "Upgrade ready", "updating": "Upgrading", "running": "Upgraded"}
PREPARE_WORDS = {"update_ready": "New version", "updating": "Preparing"}
STATE_WORDS = {"setting_up": "Setting up", "well": "All well", "needs_attention": "Needs attention",
               "paused": "Paused"}
HELD_BACK = "The archive is paused. Resume it to use this."
_STATE_MARK = {"paused": "paused", "setting_up": "installing-still", "well": "running", "needs_attention": "needs_attention"}

# the mark at the head of each row: a square on a paper checklist, ticked as the work is done
_BOX = '<rect class="box" x="2" y="2" width="20" height="20"/>'
_INK = {
    "not_installed": "", "waiting": "", "unknown": '<path class="ink" d="M9 9a3 3 0 1 1 3 3.5V14M12 17v1"/>',
    "your_turn": '<path class="ink" d="M7 8l4 4-4 4M13 16h5"/>',
    "installing": '<rect class="fill" x="5" y="5" width="14" height="14"/>',
    "installing-still": '<path class="part" d="M5 12h14v7H5z"/>',
    "updating": '<rect class="fill" x="5" y="5" width="14" height="14"/>',
    "running": '<path class="ink" d="M6.5 12.5l4 4 7.5-9"/>', "paused": '<path class="ink" d="M9 7v10M15 7v10"/>',
    "update_ready": '<path class="ink" d="M12 18V7M7.5 11L12 6.5 16.5 11"/>',
    "needs_attention": '<path class="ink" d="M12 6v8M12 16.5v1.5"/>'}


def mark(status: str) -> str:
    return (f'<svg class="mark mark-{e(status)}" viewBox="0 0 24 24" width="24" height="24" aria-hidden="true" '
            f'focusable="false">{_BOX}{_INK.get(status, "")}</svg>')


def rev(html: str) -> str:
    return hashlib.sha256(html.encode()).hexdigest()[:16]


def money(v: Optional[float]) -> str:
    if v is None:
        return "Not known yet"
    if v == 0:
        return "No monthly cost"
    return "Less than US$1 a month" if v < 1 else f"About US${v:,.0f} a month"


def money_to_come(v: Optional[float], installed: int, of: int) -> str:
    """The same, for an archive that is not all there yet: nobody pays for a service that is not installed."""
    return money(v) + (" when fully installed" if v and installed < of else "")


def _when(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


def ago(iso: Optional[str], now: float) -> str:
    t = _when(iso)
    if t is None:
        return ""
    s = max(0, int(now - t.timestamp()))
    if s < 60:
        return "just now"
    for size, word in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if s >= size:
            n = s // size
            return f"{n} {word}{'' if n == 1 else 's'} ago"
    return ""


def clock_time(iso: Optional[str], now: float) -> str:
    """10:42 today, 12 Dec 10:42 before that: this computer's own time (the page is only ever on it)."""
    t = _when(iso)
    if t is None:
        return ""
    t = t.astimezone()
    today = datetime.fromtimestamp(now, tz=timezone.utc).astimezone().date()
    return t.strftime("%H:%M") if t.date() == today else f"{t.day} {t.strftime('%b %H:%M')}"


#: "Everything is running" is only said of a check younger than this
FRESH = 3600.0


def fresh(checked_at: Optional[str], now: float) -> bool:
    return cl.age(checked_at, now) < FRESH


def checked(checked_at: Optional[str], now: float) -> str:
    return f"Checked {ago(checked_at, now)}" if checked_at else "Not checked yet"


def newer(a: Optional[str], b: Optional[str]) -> bool:
    """Is release `a` newer than `b`? Only when both are numbers that can be compared."""
    x, y = (re.match(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})", v or "") for v in (a, b))
    return bool(x and y and tuple(map(int, x.groups())) > tuple(map(int, y.groups())))


def region(r: Optional[str]) -> str:
    return dict(cl.REGIONS).get(r or "", r or "")


def count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def problem(p: dict, *, level: str = "p") -> str:
    lost = f' {e(p["lost"])}' if p["lost"] else ""
    nxt = f'<p class="next"><b>What to do:</b> {e(p["next"])}</p>' if p["next"] else ""
    return (f'<div class="trouble"><{level} class="what">{e(p["what"])}{lost}</{level}>{nxt}'
            f'{_copy(p["command"]) if p["command"] else ""}</div>')


def _button(action: str, label: str, csrf: str, *, bid: str, primary: bool = False, off: bool = False,
            about: str = "", wait: str = "", quiet: bool = False) -> str:
    """`wait`: what the button says once pressed, for a sheet that takes a moment to make (front.js)."""
    hidden = f'<span class="vh"> {e(about)}</span>' if about else ""
    return (f'<form method="post" action="{e(action)}" class="inline"{f" data-wait={chr(34)}{e(wait)}{chr(34)}" if wait else ""}><input type="hidden" name="csrf" value="{e(csrf)}">'
            f'<button type="submit" id="{e(bid)}"{" class=" + chr(34) + ("primary" if primary else "quiet") + chr(34) if primary or quiet else ""}'
            f'{" disabled" if off else ""}>{e(label)}{hidden}</button></form>')


def screen(parts: list[tuple[str, str]], *, src: str, notice: str = "", csrf: str = "", ui: str = "arann ui") -> str:
    note = f'<p class="notice" id="notice" role="alert">{e(notice)}</p>' if notice else ""
    body = "".join(f'<div class="part" data-part="{e(n)}" data-rev="{rev(h)}">{h}</div>' for n, h in parts)
    return (f'<div class="front" data-live="{e(src)}"><p class="vh" id="say" role="status" aria-live="polite"></p>'
            f'<p class="notice" id="lost-touch" hidden>This page cannot reach the Archivist on this computer. Work that '
            f'was started carries on. To open the page again, run <code>{e(ui)}</code>.</p>{note}'
            f'<div class="notice" id="look-only" hidden>You are looking only. To install or change something, open this '
            f'page from your terminal:{_copy(ui)}</div>{body}{link_session(csrf)}</div>')


def feed(parts: list[tuple[str, str]], *, busy: bool, say: str) -> dict:
    return {"busy": busy, "say": say, "parts": [{"name": n, "rev": rev(h), "html": h} for n, h in parts]}


# ── Home ───────────────────────────────────────────────────────────────────────────────────────────────

def _google(g: dict) -> str:
    if g["problem"] or not g["signed_in"]:
        p = g["problem"] or {"what": "The Archivist is not signed in to Google.", "lost": "", "command": SIGN_IN,
                             "next": "Run this in your terminal and sign in with the Google "
                                                          "account that will own your archive."}
        who = f'{e(g["account"])}, not signed in' if g["account"] else "Not signed in"
        return f'<dt>Google account</dt><dd>{who}{problem(p)}</dd>'
    return (f'<dt>Google account</dt><dd>{e(g["account"])}, signed in<details id="switch"><summary>Switch account'
            f'</summary><p>Run this in your terminal, then come back here.</p>{_copy(SIGN_IN)}</details></dd>')


def _version(a: dict, now: float) -> str:
    if not a["version"] or a["version"] == "unknown":
        return "Not known"
    line = f'Version {e(a["version"])}'
    if not a["checked_at"]:
        return f"{line}. Not checked for updates yet"
    when = f', checked {e(ago(a["checked_at"], now))}'
    if not a["latest"]:                                      # it looked, and found none it can vouch for
        return f"{line}{when}"
    if newer(a["latest"], a["version"]):
        return f'{line}. <b>Version {e(a["latest"])} is out</b>{when}'
    return f"{line}, up to date{when}"


def _updates_line(a: dict, now: float, *, csrf: str, looking: bool, missed: bool) -> str:
    said = '<p class="hint">Looking for updates now.</p>' if looking else (
        '<p class="hint">Updates could not be looked for just now. Is this computer online?</p>' if missed else "")
    return (f'{_version(a, now)}{said}<div class="look">'
            f'{_button("/acts/check-updates", "Check for updates", csrf, bid="look-updates", off=looking, quiet=True)}</div>')


def _home_state(d: dict, now: float, *, looking: bool) -> tuple[str, str, str]:
    """(what it is, when that was found out, its mark). An archive in the cloud is only "well" by a check of the last hour."""
    if d["state"] != "well" or d["where"] == "local":
        return STATE_WORDS[d["state"]], "", _STATE_MARK[d["state"]]
    todo = f'{"One thing" if d["to_do"] == 1 else count(d["to_do"], "thing")} for you to do' if d["to_do"] else ""
    if not fresh(d["checked_at"], now):
        return todo or "Installed", "Checking now" if looking else checked(d["checked_at"], now), "your_turn" if todo else "unknown"
    return f"Running. {todo}" if todo else STATE_WORDS["well"], checked(d["checked_at"], now), "your_turn" if todo else "running"


def _not_set_up(error: Optional[str]) -> Optional[dict]:
    """The one failure waiting does not mend: this copy of the Archivist was never set up (what `arann/arann` prints)."""
    if "arann is not set up yet" not in (error or ""):
        return None
    return {"what": "This copy of the Archivist is not set up yet.", "lost": "", "next": "Run this in your terminal, then try again.",
            "command": shlex.quote(str(Path(__file__).resolve().parents[4] / "ops" / "setup.sh"))}


def _gated(src: str, key: str, pid: str) -> str:
    """Where front.js puts what a command printed, or the commands themselves. They are never in the page: anyone on this
    computer can read a page, so it asks `src` for them with the session (server.py, `/acts/details/`)."""
    return f'<pre class="m log" tabindex="0" id="{e(pid)}" data-details="{e(src)}" data-key="{e(key)}">Reading it.</pre>'


def home_parts(r: cl.Reading, *, now: float, busy: set, csrf: str = "", looking: frozenset = frozenset(),
               updates: str = "") -> tuple[list[tuple[str, str]], str]:
    """(parts, the sentence a screen reader hears when it changes). `looking`: the deployments whose services are being
    checked now. `updates`: "looking" while a newer release is looked for, "missed" when the person's own look failed."""
    if r.record is None:
        p = _not_set_up(r.error) or {
            "what": "Your deployments could not be read.", "lost": "", "command": None,
            "next": "Wait a moment and try again. Archives that run on this computer are still under “On this computer”."}
        return [("top", f'<h1>Archivist</h1>{problem(p)}<p><a class="button" href="/?refresh=1">Try again</a></p>'
                        f'<details id="why"><summary>Details</summary>{_gated("/acts/details/", "", "why-text")}</details>')], p["what"]
    h, stale = r.record, ""
    if r.error:
        stale = (f'<p class="notice">This could not be read again just now, so it is from '
                 f'{e(ago(datetime.fromtimestamp(r.at, tz=timezone.utc).isoformat(), now))}.</p>')
    version = _updates_line(h["archivist"], now, csrf=csrf, looking=updates == "looking", missed=updates == "missed") \
        if h["deployments"] else _version(h["archivist"], now)
    facts = (f'<h1>Archivist</h1>{stale}<dl class="facts">{_google(h["google"])}<dt>Archivist</dt>'
             f'<dd>{version}</dd></dl>')
    if not h["deployments"]:
        body = ('<section class="empty"><h2>Set up your first archive</h2>'
                '<p>An archive keeps your files and a permanent record of them. This page installs the services it needs '
                'in your own Google Cloud project, one at a time, and keeps them updated. You see what each one is and '
                'what it costs before anything is made.</p>'
                '<p>Have ready: a Google Cloud project with billing turned on, and pen and paper for your recovery '
                'words. This page never asks for those words.</p>'
                '<p><a class="button" id="new" href="/new">New deployment</a></p></section>')
        return [("top", facts), ("list", body)], ""
    rows, words = [], []
    for d in h["deployments"]:
        word, when, m = ("Working", "", "installing") if d["name"] in busy else _home_state(d, now, looking=d["name"] in looking)
        words.append(f'{d["name"]}: {word.lower()}')
        local = d["where"] == "local"
        href = "/overview" if local else f'/d/{d["name"]}'
        go = "Continue" if d["state"] == "setting_up" and not local else "Open"
        place = "On this computer" if local else e(d["project"] or "No project yet")
        ups = f'<b>{d["updates"]} waiting</b>' if d["updates"] else "None"
        rows.append(
            f'<tr><th scope="row"><span class="named">{mark(m)}<span>{e(d["name"])}<small>{e(word)}</small>'
            f'{f"<small>{e(when)}</small>" if when else ""}</span></span></th>'
            f'<td data-label="Google project">{place}</td>'
            f'<td data-label="Services">{"Paused" if d["state"] == "paused" else f"""{d["services_well"]} of {d["services_total"]} ready"""}</td>'
            f'<td data-label="Updates">{ups}</td><td data-label="Cost (estimated)">{e(money_to_come(d["monthly_usd"], d["services_well"], d["services_total"]))}</td>'
            f'<td class="go"><a class="button" id="go-{e(d["name"])}" href="{e(href)}">{go}'
            f'<span class="vh"> {e(d["name"])}</span></a></td></tr>')
    body = ('<div class="bar"><h2>Your deployments</h2><a class="button quiet" id="new" href="/new">New deployment</a></div>'
            '<table class="deps"><thead><tr><th scope="col">Name</th><th scope="col">Google project</th>'
            '<th scope="col">Services</th><th scope="col">Updates</th><th scope="col">Cost (estimated)</th>'
            f'<th scope="col"><span class="vh">Open</span></th></tr></thead><tbody>{"".join(rows)}</tbody></table>')
    return [("top", facts), ("list", body)], "; ".join(words)


def new_page(csrf: str, *, values: Optional[dict] = None, error: str = "") -> str:
    v = values or {}
    opts = "".join(f'<option value="{e(k)}"{" selected" if k == v.get("region") else ""}>{e(name)} ({e(k)})</option>'
                   for k, name in cl.REGIONS)
    bad = f'<p class="notice" role="alert" id="new-error">Not yet: {e(error)}.</p>' if error else ""
    return f"""<div class="front"><h1>New deployment</h1>
<p class="lede">A deployment is one archive in one Google Cloud project of yours. You see what will happen before anything is made.</p>{bad}
<form method="post" action="/new" class="stack"><input type="hidden" name="csrf" value="{e(csrf)}">
<label for="name">Name</label><p class="hint" id="name-hint">Small letters, numbers and dashes, such as family-archive.</p>
<input id="name" name="name" required maxlength="41" pattern="[a-z][a-z0-9\\-]*" autocomplete="off" autocapitalize="none" spellcheck="false" aria-describedby="name-hint" value="{e(v.get("name"))}">
<label for="project">Google project ID</label><p class="hint" id="project-hint">The ID, not the display name. It is on the Google Cloud console's front page.</p>
<input id="project" name="project" required maxlength="30" pattern="[a-z][a-z0-9\\-]*" autocomplete="off" autocapitalize="none" spellcheck="false" aria-describedby="project-hint" value="{e(v.get("project"))}">
<label for="region">Region</label><p class="hint" id="region-hint">Where your archive is kept. Choose the one nearest to the people who use it. <b>It cannot be changed later.</b></p>
<select id="region" name="region" required aria-describedby="region-hint"><option value="">Choose a region</option>{opts}</select>
<div class="sheet-buttons"><button type="submit" class="primary">Continue</button><a class="button quiet" href="/">Cancel</a></div>
</form></div>"""


# ── one deployment ─────────────────────────────────────────────────────────────────────────────────────

def _status_words(s: dict, *, name_wait: bool = False) -> str:
    """`name_wait` on the first waiting row only: ten rows saying what they all wait for is noise. Every row's Details
    has the whole list."""
    if s["id"] in cl.STEPS and s["status"] in (*cl.READY, "paused"):       # a step that is done does not pause
        return "Done"
    if s["id"] == cl.CHAIN_UPGRADE:
        if s["status"] == "update_ready" and "update" not in s["actions"]:
            return WORDS["unknown"]                          # a step this page cannot start: never "ready"
        words = PREPARE_WORDS if s["stage"] == "prepare" else CHAIN_WORDS
        return words.get(s["status"], WORDS[s["status"]])
    if name_wait and s["status"] == "waiting" and s["waits_on"]:
        return f'Waiting for {s["waits_on"][0]}'
    return WORDS[s["status"]]


def _primary(s: dict) -> Optional[tuple[str, str]]:
    """The one obvious action for a row: (verb, label)."""
    order = {"needs_attention": ("retry", "update", "install"), "update_ready": ("update",),
             "not_installed": ("install",), "waiting": ("install",), "your_turn": ("retry", "install"),
             "running": ("open",)}.get(s["status"], ())
    label = {"retry": "Try again", "update": "Update", "install": "Install", "open": "Open"}
    for a in order:
        if a in s["actions"] and (a != "open" or s["url"]):
            if s["status"] == "your_turn":
                return a, "Continue"
            if a == "update" and s["id"] == cl.CHAIN_UPGRADE:
                return a, "Prepare" if s["stage"] == "prepare" else "Upgrade"
            return a, label[a]
    return None


def _row(dep: str, s: dict, *, csrf: str, busy: bool, name_wait: bool = False, now: Optional[dict] = None) -> str:
    """`now`: what is being done to this service, shown under it."""
    sid, name, step = s["id"], s["name"], s["id"] in cl.STEPS
    shown = "running" if step and s["status"] in (*cl.READY, "paused") else s["status"]
    act = _primary(s)
    if act is None:
        button = ""
    elif act[0] == "open":
        button = (f'<a class="button quiet" id="a-{e(sid)}" href="{e(s["url"])}" target="_blank" rel="noopener noreferrer">'
                  f'Open<span class="vh"> {e(name)} in a new tab</span></a>')
    else:
        button = _button(f"/d/{dep}/{sid}/{act[0]}", act[1], csrf, bid=f"a-{sid}", off=busy, about=name)
    ver = "" if step else e(s["version"])
    if ver and s["latest"] and s["version"] and s["latest"] != s["version"]:
        ver = f'{ver} <span aria-hidden="true">→</span><span class="vh">to</span> {e(s["latest"])}'
    turn = ""
    if s["status"] == "your_turn" and s["your_turn"]:
        t = s["your_turn"]
        run = (f'<p>Run this in your terminal:</p>{_copy(t["command"])}<p class="hint">This page notices when it is '
               'done.</p>' if t["command"] else "")
        turn = f'<div class="turn"><p class="what">{e(t["why"])}</p>{run}</div>'
    trouble = problem(s["problem"]) if s["problem"] else ""
    undo = ""
    if "rollback" in s["actions"]:
        undo = _button(f"/d/{dep}/{sid}/rollback", "Go back to the version before", csrf, bid=f"b-{sid}", off=busy,
                       about=f"for {name}")
    makes = "".join(f"<li>{e(m)}</li>" for m in s["makes"])
    log = _gated(f"/acts/details/{dep}", sid, f"l-{sid}") if s["details"] else ""
    waits = f'<p>Waits for: {e(", ".join(s["waits_on"]))}.</p>' if s["status"] == "waiting" and s["waits_on"] else ""
    if s["status"] == "paused" and not step:
        waits = f"<p>{HELD_BACK}</p>"
    # an upgrade has no monthly cost to know: what it makes says it
    cost = "" if sid == cl.CHAIN_UPGRADE and s["monthly_usd"] is None else f'<p>{e(money(s["monthly_usd"]))}.</p>'
    # the one-line purpose is the summary, so a closed row is two lines and its details open right under it
    more = (f'<details id="d-{e(sid)}"><summary><span class="what">{e(s["what"])}</span> <span class="more">Details'
            f'<span class="vh"> of {e(name)}</span></span></summary>{waits}{cost}'
            f'{f"<p>What it makes:</p><ul>{makes}</ul>" if makes else ""}{undo}{log}</details>')
    doing = ""
    if now and now["service"] == sid:
        at = f'<p>Now: {e(now["doing"])}</p>' if now["doing"] else ""
        inter = f'<p class="hint">{e(now["interrupts"])}</p>' if now["interrupts"] else ""
        doing = f'<div class="doing">{at}{_steps(now)}{inter}</div>'
    below = f'<div class="below">{doing}{turn}{trouble}</div>' if doing or turn or trouble else ""
    return (f'<div class="row is-{e(shown)}">{mark(shown)}<h3>{e(name)}</h3>'
            f'<p class="status">{e(_status_words(s, name_wait=name_wait))}</p><p class="ver">{ver}</p>'
            f'<div class="act">{button}</div>{more}{below}</div>')


#: the steps after the services: (name, its parts in order). {con} and {room} become links in the step that is next
_FINISH = {
    "first-file": ("Put your first file in your archive", (
        "In the {con}, open People and choose Add person. Add yourself, choose Make their invite, and copy the link.",
        "In the {room}, choose Join an archive and paste the link. It makes this computer's keys. Write down on paper all the "
        "words it shows you.",
        "Back in the console, approve this computer in the Inbox. Tick that it is a laptop or desktop.",
        "Back in the Reading Room, finish joining. Then open a book, add a file and push it.")),
    "namespace": ("Make a namespace", ("A namespace is a place for books, such as one for a project.",
                                       "In the {con}, open Namespaces and make one.")),
    "another-computer": ("Add another of your computers", (
        "In the {con}, open your own page under People, choose Add a machine and copy the link.",
        "Paste it in the Reading Room on the other computer. It makes keys of its own.",
        "Confirm it in the {room} on this computer, under Me. Then approve it in the console's Inbox, "
        "and tick that it is a laptop or desktop.")),
    "invite-person": ("Invite a person", (
        "In the {con}, open People, choose Add person, then Make their invite, and send them the link.",
        "They paste it in the Reading Room on their own computer.", "Approve them in the console's Inbox. Tick that it is a "
        "laptop or desktop, if it is one.")),
    cl.SOURCE: ("Keep your chain's source code too", (
        "Your chain runs the standard Metarium code, which is public. Your archive already records exactly which version.",
        "You can also keep a copy of the code itself in your archive.")),
}


def finish_part(dep: str, c: dict, *, csrf: str, busy: bool) -> str:
    """The end of the setup: the person's own first file, then the tutorials. "" until everything runs."""
    steps = cl.finishing(c)
    if not steps:
        return ""
    at = {s["id"]: s["url"] for s in c["services"]}

    def link(url: Optional[str], text: str) -> str:
        return (f'<a href="{e(url)}" target="_blank" rel="noopener noreferrer">{text}<span class="vh"> in a new tab</span></a>'
                if url else text)
    links = {"con": link(c["console_url"], "console"), "room": link(at.get(cl.ROOM), "Reading Room")}
    left = [s for s in steps if s["state"] == "to_do"]
    out = []
    for s in steps:
        name, parts = _FINISH[s["id"]]
        go, off = f"/acts/finish/{dep}/{s['id']}", busy

        def button(state: str, label: str, quiet: bool = True) -> str:
            return _button(f"{go}/{state}", label, csrf, bid=f"f-{s['id']}-{state}", off=off, quiet=quiet, about=name)
        if s["state"] == "to_do":
            first = (_button(f"/d/{dep}/{cl.SOURCE}/file", "File it", csrf, bid="f-source", off=off, quiet=True, about=name)
                     if s["id"] == cl.SOURCE else button("done", "Done", quiet=False))
            acts, status = first + button("skipped", "Skip"), "Optional" if s["optional"] else "To do"
        else:
            acts = "" if s["id"] == cl.SOURCE and s["state"] == "done" else button("to_do", "Show again")
            status = "Done" if s["state"] == "done" else "Skipped"
        how = "".join(f"<li>{p.format(**links)}</li>" for p in parts)
        kind = {"done": "running", "skipped": "paused"}.get(s["state"], "not_installed")
        out.append(f'<li class="disk">{mark(kind)}<div><h3>{e(name)}</h3><details id="d-f-{e(s["id"])}"{" open" if left and s is left[0] else ""}>'
                   f'<summary>How</summary><ol>{how}</ol></details></div><p class="status">{status}</p>'
                   f'<div class="act">{acts}</div></li>')
    need = [s for s in left if not s["optional"]]
    said = (f'{count(len(need), "step")} left. Your chat can do them with you: open '
            f'{link(c.get("first_steps"), "First steps in the Reading Room")}. Or do them '
            'yourself, here. A step is ticked when your Reading Room sees it done, or when you choose Done. You can skip any.' if need else
            "Your setup is complete.")
    return f'<h2 id="finish" tabindex="-1">Finish your setup</h2><p class="hint">{said}</p><ul class="disks">{"".join(out)}</ul>'


def source_facts() -> tuple[str, list]:
    return "Keep your chain's source code in your archive", [
        ("What happens", "The Metarium source your chain was built from is copied into your chain's own code book."),
        ("Do you need it?", "No. It is standard public code, and your archive already records which version your chain runs."),
        ("Cost", "Next to nothing: a few megabytes of storage."),
        ("Can it be undone?", "No. What is filed in a book stays in its history.")]


def _steps(now: dict) -> str:
    n, of = now["step"], now["of"]
    if not (0 < n <= of) or of == 1:                         # "step 1 of 1" says nothing
        return ""
    bars = "".join(f'<i class="{"past" if i < n else "here" if i == n else ""}"></i>' for i in range(1, of + 1)) if of <= 12 else ""
    return f'<p class="steps">Step {n} of {of}{f"<span aria-hidden={chr(34)}true{chr(34)}>{bars}</span>" if bars else ""}</p>'


_DOING = {"install": "Installing", "update": "Updating", "rollback": "Going back a version of", "retry": "Trying again:",
          "new": "Setting up", "copy": "Copying your archive onto"}
_POWER = {"pausing": "Pausing the archive", "resuming": "Resuming the archive", "pause": "Pausing the archive",
          "resume": "Resuming the archive"}
WAIT = "Looking at what it costs"


def _gb(n: int) -> str:
    return f"{n / 1e9:,.1f} GB" if n >= 1e8 else f"{max(1, round(n / 1e6))} MB"


def _power(dep: str, p: dict, *, csrf: str, busy: bool, primary: bool = False) -> str:
    verb = (p["actions"] or [""])[0]
    return _button(f"/d/{dep}/{cl.ARCHIVE}/{verb}", f"{verb.capitalize()} archive", csrf, bid="power", off=busy,
                   primary=primary, wait=WAIT) if verb else ""


def _power_line(p: dict) -> str:
    """What the button is about, in money: said before anybody presses it."""
    if p["paused_usd"] is None or p["running_usd"] is None:
        return "Not using it for a while? Pausing stops most of the cost. You see how much first."
    return f'Running: {money(p["running_usd"]).lower()}. Paused: {money(p["paused_usd"]).lower()}.'.replace("us$", "US$")


def _held(dep: str, p: dict, *, csrf: str, busy: bool, now: float) -> tuple[str, str, str, str]:
    """The panel of an archive that is not running: (kind, heading, text, button)."""
    button = _power(dep, p, csrf=csrf, busy=busy, primary=True)
    kept = "Nothing is deleted."
    if p["state"] == "paused":
        since = f'Paused since {clock_time(p["since"], now)}. ' if p["since"] else ""
        cost = (f'It costs {money(p["paused_usd"])[0].lower()}{money(p["paused_usd"])[1:]} like this'
                + (f', and {money(p["running_usd"])[0].lower()}{money(p["running_usd"])[1:]} when it runs' if p["running_usd"] is not None else "")
                + ". " if p["paused_usd"] is not None else "")
        return ("paused", "The archive is paused", f"<p>{e(since)}{e(cost)}</p><p>Nobody can open it or add to it until you "
                f"resume it. {kept}</p>", button)
    if p["state"] == "pausing":
        return ("bad", "Pausing did not finish", f"<p>Part of the archive is stopped. {kept} Resume it to use it again, or "
                f"finish pausing it from your terminal:</p>{_copy(f'arann pause {dep} --target gcp')}", button)
    if p["state"] == "resuming":
        return ("bad", "Resuming did not finish", f"<p>{kept} Choose Resume archive again: it carries on from where it "
                "stopped.</p>", button)
    return ("bad", "The archive may be paused", "<p>This computer's note of it cannot be read, so nothing can be started from "
            f"here. {kept} Run this in your terminal to see how it stands:</p>{_copy(f'arann where {dep}')}", "")


def _chain_words(s: Optional[dict]) -> str:
    return "Preparing the chain upgrade" if s and s["stage"] == "prepare" else "Upgrading your chain"


_SWITCH = {cl.AUTO_ON: "Turning on automatic updates", cl.AUTO_OFF: "Turning off automatic updates"}
_NAP = {cl.NAP_ON: "Turning on auto-pause", cl.NAP_OFF: "Turning off auto-pause", cl.NAP_WAKE: "Waking the archive"}


def _job_words(c: Optional[dict], dep: str, job) -> str:
    if job.verb in _SWITCH or job.verb in _NAP:
        return {**_SWITCH, **_NAP}[job.verb]
    if job.verb == "finish":
        return "Filing your chain's source code" if job.subject == cl.SOURCE else "Saving your step"
    verb = _DOING.get(job.verb, "Working on")
    if job.verb == "new":
        return f"{verb} {dep}"
    if job.subject == cl.ARCHIVE:
        return _POWER.get(job.verb, "Working on your archive")
    if job.subject == "all":
        if job.verb == "update" and c and c["archivist"]:
            return f"{verb} the Archivist"
        return f"{verb} your services"
    if job.subject == cl.CHAIN_UPGRADE:
        return _chain_words(cl.service(c, job.subject) if c else None)
    s = cl.service(c, job.subject) if c else None
    return f"{verb} {s['name'] if s else job.subject}"


def _now(dep: str, c: Optional[dict], *, csrf: str, busy: bool, job, error: Optional[str] = None,
         copying: Optional[dict] = None, now: float = 0.0, looking: bool = False, missed: bool = False,
         chain_down: bool = False) -> tuple[str, str]:
    """The panel that always answers "what is happening, and what do I do next": (html, its sentence). `looking`: the
    services are being checked; `missed`: a check the person asked for did not finish; `chain_down`: a copy says so."""
    def panel(kind: str, head: str, text: str = "", buttons: str = "") -> tuple[str, str]:
        return (f'<section class="now now-{kind}" aria-labelledby="now-h"><h2 id="now-h">{e(head)}</h2>{text}'
                f'{f"<div class={chr(34)}svc-acts{chr(34)}>{buttons}</div>" if buttons else ""}</section>', head)
    safe = '<p class="hint">You can close this page. The work carries on, and the page shows where it is when you come back.</p>'
    n = c["now"] if c else None
    if n:
        s = cl.service(c, n["service"]) if n["service"] else None
        verb = {"updating": "Updating", "installing": "Installing"}.get(s["status"] if s else "", "Working on")
        head = (_POWER.get((c["pause"] or {}).get("state"), "Working on your archive") if n["service"] == cl.ARCHIVE else
                _chain_words(s) if s and s["id"] == cl.CHAIN_UPGRADE else
                f'{verb} {s["name"] if s else "your deployment"}')
        if s:                                                # its steps are under its own row
            well, of = cl.ready(c)
            text = f'<p>{well} of {of} ready. <a href="#s-{e(s["id"])}">See the current step</a></p>'
        else:
            text = ((f'<p class="doing">{e(n["doing"])}</p>' if n["doing"] else "") + _steps(n)
                    + (f'<p>{e(n["interrupts"])}</p>' if n["interrupts"] else ""))
        html, _ = panel("busy", head, text + safe)
        step = f' Step {n["step"]} of {n["of"]}.' if 0 < n["step"] <= n["of"] != 1 else ""
        return html, f'{head}. {_full(n["doing"]) if n["doing"] else ""}{step}'
    if copying:                                              # its steps are in its own section
        return panel("busy", f'Copying your archive onto {copying["label"]}',
                     f'<p class="doing">{e(copying["doing"])}</p>{_far(copying)}<p>Keep the disk connected. At the start '
                     'your chain stops for a moment, while its history is saved, and starts again by itself. After that your '
                     'archive works as usual. Installing, updating and pausing wait until the copy is done.</p>')
    if busy:
        words = _job_words(c, dep, job) if job and job.state == "running" else "Working"
        return panel("busy", words, "<p>It has started. The steps show here in a moment.</p>" + safe)
    failed = job is not None and job.state == "failed"
    if c is None:
        if failed and job.verb == "new":
            return panel("bad", f"{dep} could not be set up", "<p>Open Details to see why, then try again.</p>",
                         '<a class="button" href="/new">Try again</a>')
        p = _not_set_up(error)
        if p:
            return panel("bad", "This copy of the Archivist is not set up yet",
                         f'<p><b>What to do:</b> {e(p["next"])}</p>{_copy(p["command"])}',
                         '<a class="button" href="?refresh=1">Try again</a>')
        return panel("bad", "This deployment could not be read",
                     "<p>Wait a moment and try again. If it stays like this, open Details to see why.</p>",
                     '<a class="button" href="?refresh=1">Try again</a>')
    if cl.held_back(c):
        kind, head, words, button = _held(dep, c["pause"], csrf=csrf, busy=busy, now=now)
        return panel(kind, head, words, button)
    left, ups, no = cl.installs(c), cl.updates(c), [s for s in cl.blocked(c) if s["status"] == "not_installed"]
    rows = c["services"]
    well, of = cl.ready(c)
    install = _button(f"/d/{dep}/all/install", "Install all", csrf, bid="all-install", primary=True) if any(map(cl.can_start, left)) else ""
    update = _button(f"/d/{dep}/all/update", "Update all" if ups else "Update the Archivist", csrf, bid="all-update",
                     primary=not left) if ups or c["archivist"] else ""
    look = _button(f"/acts/check/{dep}", "Check now", csrf, bid="look-now", off=looking, quiet=True) if cl.can_look(c) else ""
    seen = ("Checking now that every service answers." if looking else checked(c["checked_at"], now) + "."
            + (" The last check did not finish. Is this computer online?" if missed else ""))
    seen = f'<p class="hint">{e(seen)}</p>' if look else ""
    known = fresh(c["checked_at"], now)
    # never of an older look: a service can stop at any time
    all_run = ("Everything is running" if known else "Everything was running when it was last checked" if c["checked_at"] else
               "Everything is installed")
    if chain_down:
        return panel("bad", "Your chain may be stopped", "<p>Saving its history for a copy did not end well. Nothing is lost.</p>"
                     '<p><a href="#copies">See what happened and what to do</a></p>', look)
    bad = [s for s in rows if s["status"] == "needs_attention"]
    if bad:
        more = f"<p>{well} of {of} ready.</p>"
        return panel("bad", f'{bad[0]["name"]} needs attention' if len(bad) == 1 else f"{len(bad)} things need attention",
                     f'{more}<p><a href="#s-{e(bad[0]["id"])}">See what happened and what to do</a></p>{seen}', update + look)
    turn = next((s for s in rows if s["status"] == "your_turn"), None)
    if turn and cl.backup_due(c):
        return panel("turn", f'{all_run}. One thing for you to do', f'<p><a href="#s-{e(turn["id"])}">Show me the step</a></p>{seen}',
                     update + look)
    if turn:
        return panel("turn", f'Your turn: {turn["name"]}',
                     f'<p>{well} of {of} ready. The next step is one only you can do.</p>'
                     f'<p><a href="#s-{e(turn["id"])}">Show me the step</a></p>', update)
    if failed and _still_failed(c, job):
        words = _job_words(c, dep, job)
        return panel("bad", f"{words} did not finish", "<p>Open Details at the end of this page to see why, then try "
                                                       "again.</p>", install + update)
    cannot = "".join(f'<p>{e(s["name"])} cannot be installed here yet. <a href="#s-{e(s["id"])}">See why</a></p>' for s in no)
    if no and not install:
        return panel("bad", f'{no[0]["name"]} cannot be installed here yet',
                     f'<p>{well} of {of} ready.</p><p><a href="#s-{e(no[0]["id"])}">See why</a></p>', update)
    if left:
        if not well:
            return panel("calm", "Nothing is installed yet",
                         "<p>Install everything in order, or one service at a time. You see what is made and what it "
                         "costs before you confirm.</p>" + cannot, install + update)
        return panel("calm", f"{well} of {of} ready", f"<p>{len(left)} left to install.</p>{cannot}", install + update)
    chain = cl.service(c, cl.CHAIN_UPGRADE)
    offer = chain["stage"] if chain and chain["status"] == "update_ready" and "update" in chain["actions"] else None
    chain_line = {"prepare": "<p>There is a new version of your chain. Preparing it does not change your chain.</p>",
                  "upgrade": "<p>The chain upgrade has its own button, because it cannot be undone.</p>"}.get(offer, "")
    u = c["updates"]
    cut = ("The last automatic update did not finish." if u and u["problem"] else
           "Automatic updates are on, but they do not work now." if u and u["automatic"] and not u["timer"] else "")
    cut = f'<p>{cut} <a href="#updates">See what to do</a></p>' if cut else ""
    if ups:
        return panel("ready", f'{all_run}. {count(len(ups), "update")} ready',
                     f"{cut}<p>Each new version is checked before it takes over.</p>{chain_line}{seen}", update + look)
    if c["archivist"]:
        to = c["archivist"]["archivist"]["to"]
        return panel("ready", f"{all_run}. A new version of the Archivist is ready",
                     f"{cut}<p>Version {e(to)} changes the Archivist on this computer only. Your services already run the newest "
                     f"of theirs, so they stay as they are.</p>{chain_line}{seen}", update + look)
    if chain_line:
        return panel("ready", "Chain upgrade ready" if offer == "upgrade" else f"{all_run}. A chain upgrade can be prepared",
                     cut + chain_line + seen, look)
    todo = [x for x in cl.finishing(c) if x["state"] == "to_do" and not x["optional"]]
    if todo:
        return panel("turn", f"{all_run}. Now {_FINISH[todo[0]['id']][0][0].lower()}{_FINISH[todo[0]['id']][0][1:]}",
                     f'{cut}<p>{count(len(todo), "step")} left to finish your setup. <a href="#finish">Show me</a></p>{seen}', look)
    if rows and well == of:
        return panel("well" if known else "calm", f"{all_run} and up to date" if known else all_run,
                     f'{cut or ("<p>There is nothing you need to do.</p>" if known else "")}{seen}', look)
    return panel("calm", f"{well} of {of} ready")


def _still_failed(c: dict, job) -> bool:
    """Is what a failed job was for still to do? Once it is done, by whoever, the failure is history."""
    if job.verb in ("new", "resume", "copy"):       # a resume that stopped, and a copy, say it in their own place
        return False
    if job.verb == "pause":
        return not cl.held_back(c)
    if job.verb in _SWITCH:
        u = c["updates"]
        return bool(u) and (u["automatic"] and u["timer"]) != (job.verb == cl.AUTO_ON)
    if job.verb in _NAP:
        z = c["auto_pause"]
        return bool(z) and (z["state"] in ("asleep", "failed") if job.verb == cl.NAP_WAKE else z["on"] != (job.verb == cl.NAP_ON))
    if job.verb == "finish":
        step = cl.finish_step(c, job.subject)
        return bool(step) and step["state"] == "to_do"
    if job.subject == "all":
        return bool(cl.installs(c) if job.verb == "install" else cl.updates(c) or c["archivist"])
    s = cl.service(c, job.subject)
    return s is not None and (s["status"] not in cl.READY or (s["status"] == "update_ready" and job.verb in ("update", "retry")))


def _far(d: dict) -> str:
    """How far a copy is. Before it is known how much there is, only what it is doing."""
    if not d["of"]:
        return ""
    done = min(d["done"], d["of"])
    return (f'<p class="far"><progress max="{d["of"]}" value="{done}" aria-label="How far the copy is"></progress> '
            f'{_gb(done)} of {_gb(d["of"])}</p>')


def _copying(k: Optional[dict]) -> Optional[dict]:
    n = k["now"] if k else None
    disk = next((d for d in k["disks"] if d["volume"] == n["volume"]), None) if n else None
    return {**n, "label": disk["label"] if disk else "your disk"} if n else None


def _chain_down(c: Optional[dict], copies: Optional[cl.Reading]) -> bool:
    """Did the last copy leave the chain without knowing that it runs again? arann's own words say so, in capitals. Only
    while the chain node itself needs attention: once it answers, that is history."""
    node = cl.service(c, "chain-node") if c else None
    if node is None or node["status"] != "needs_attention":
        return False
    p = copies.record["problem"] if copies and copies.record else None
    return bool(p and "CHAIN MAY BE STOPPED" in p["what"])


def _disk(dep: str, d: dict, *, csrf: str, busy: bool, copying: bool, now: float) -> str:
    where = {"connected": "Connected", "locked": "Connected, but locked", "away": "Not connected"}[d["state"]]
    if copying:
        state, kind = "Copying now", "updating"
    elif not d["last_copy"]:
        state, kind = "Nothing copied yet", "not_installed"
    elif d["complete"]:
        state, kind = f'Copied {ago(d["last_copy"], now)}', "running"
    else:
        state, kind = f'Part copied {ago(d["last_copy"], now)}', "installing-still"
    more = [where]
    if d["behind_blocks"] and d["last_copy"] and not copying:
        more.append(f'{d["behind_blocks"]:,} new block{"" if d["behind_blocks"] == 1 else "s"} since')
    if d["free_gb"] is not None:
        more.append(f'{d["free_gb"]:,.0f} GB free')
    name = d["label"] + (f' <small class="m">{e(d["volume"])}</small>' if d["label"] != d["volume"] else "")
    label = e(d["label"]) + name[len(d["label"]):]
    button = _button(f'/d/{dep}/{d["volume"]}/copy', "Copy now", csrf, bid=f'c-{d["volume"]}', off=busy,
                     about=f'onto {d["label"]}') if d["actions"] else ""
    return (f'<li class="disk">{mark(kind)}<div><h3>{label}</h3><p class="hint">{e(" · ".join(more))}</p></div>'
            f'<p class="status">{e(state)}</p><div class="act">{button}</div></li>')


def copies_part(dep: str, r: cl.Reading, *, csrf: str, busy: bool, now: float) -> str:
    """"Copies on your hard drives". Setting a disk up erases it, so that is a command and never a button."""
    k = r.record
    top = ('<h2 id="copies" tabindex="-1">Copies on your hard drives</h2><p class="hint">Your whole archive on a disk you hold, encrypted. If anything '
           'ever happens to your Google project, you still have it.</p>')
    if k is None:
        return top + '<p class="notice">Your copies could not be read just now. The archive itself is not affected.</p>'
    copying = _copying(k)
    disks = "".join(_disk(dep, d, csrf=csrf, busy=busy, copying=bool(copying) and copying["volume"] == d["volume"], now=now)
                    for d in k["disks"])
    note = f'<p>{e(k["note"])}</p>' if k["note"] else ""
    cost = (f'<p class="hint">The first copy costs about US${max(k["cost_usd_estimate"], 0.01):,.2f}: Google charges for what is '
            'downloaded.</p>' if k["cost_usd_estimate"] else "")
    t, turn = k["your_turn"], ""
    if t and not copying:
        run = f'<p>Run this in your terminal:</p>{_copy(t["command"])}' if t["command"] else ""
        turn = f'<div class="turn"><p class="what"><b>Your turn.</b> {e(t["why"])}</p>{run}</div>'
    return (f'{top}{note}{f"<ul class={chr(34)}disks{chr(34)}>{disks}</ul>" if disks else ""}'
            f'{problem(k["problem"]) if k["problem"] and not copying else ""}{cost}{turn}')


def updates_part(dep: str, c: dict, *, csrf: str, busy: bool) -> str:
    """"Update automatically". Turning it on has a sheet; turning it off asks nothing."""
    u = c["updates"]
    on = _button(f"/d/{dep}/{cl.ARCHIVE}/{cl.AUTO_ON}", "Turn on", csrf, bid="auto-on",
                 off=busy, quiet=True, about="automatic updates")
    off = _button(f"/acts/{cl.AUTO_OFF}/{dep}", "Turn off", csrf, bid="auto-off", off=busy, quiet=True, about="automatic updates")
    if not u["automatic"]:
        kind, state, buttons = "not_installed", "Off", on
        text = "New releases wait until you choose Update. The Archivist can also install them for you, once a day."
    elif not u["timer"]:
        kind, state, buttons = "needs_attention", "On, but not working", on + off
        text = ("The timer that looks for new releases is not running on this computer, so nothing updates by itself. Turn it on "
                "again.")
    else:
        kind, state, buttons = "running", "On", off
        text = ("Once a day while this computer is on" + (", but not while the archive is paused" if cl.held_back(c) else "")
                + ". Releases that change how things work, and chain upgrades, still wait for you.")
    return (f'<h2 id="updates" tabindex="-1">Updates</h2>{problem(u["problem"]) if u["problem"] else ""}<ul class="disks"><li class="disk">'
            f'{mark(kind)}<div><h3>Update automatically</h3><p class="hint">{e(text)}</p></div>'
            f'<p class="status">{e(state)}</p><div class="act">{buttons}</div></li></ul>')


def _hours(n: int) -> str:
    return "1 hour" if n == 1 else f"{n} hours"


def _nap_form(dep: str, z: dict, csrf: str, *, off: bool) -> str:
    """How long without use, and the button that opens the sheet."""
    pick = "".join(f'<option value="{n}"{" selected" if n == z["hours"] else ""}>{_hours(n)}</option>' for n in cl.HOURS)
    dead = " disabled" if off else ""
    return (f'<form method="post" action="/d/{e(dep)}/{cl.ARCHIVE}/{cl.NAP_ON}" class="inline"><input type="hidden" name="csrf" '
            f'value="{e(csrf)}"><label for="nap-hours" class="vh">Sleep after this long without use</label>'
            f'<select id="nap-hours" name="hours"{dead}>{pick}</select> <button type="submit" id="nap-on" class="quiet"{dead}>'
            f'{"Change" if z["on"] else "Let it sleep"}<span class="vh"> after this long without use</span></button></form>')


#: both sides of the choice, wherever it is made. Neither is the better one, and no time or amount is named: both differ
SLEEPS = ("The chain node stops while nobody uses your archive, so it costs less. It starts again by itself when somebody needs it, "
          "and that can take a few minutes. Files can still be opened while it sleeps.")
STAYS_ON = "Blocks are produced without a break, and nobody waits for the chain to wake. The chain node costs the same all the time."


def nap_choice(hours: int, on: bool) -> str:
    return (f'<p class="hint" id="nap-choice">Both are good choices, and you can change it at any time.</p>'
            f'<dl class="facts"><dt>Let it sleep after {_hours(hours)} without use{" (now)" if on else ""}</dt><dd><p>{e(SLEEPS)}</p></dd>'
            f'<dt>Keep it on all the time{"" if on else " (now)"}</dt><dd><p>{e(STAYS_ON)}</p></dd></dl>')


def nap_part(dep: str, c: dict, *, csrf: str, busy: bool, now: float) -> str:
    """The choice: let the chain node sleep, or keep it on. Letting it sleep, or changing the hours, has a sheet; keeping it on and
    Wake now ask nothing."""
    z, held = c["auto_pause"], cl.held_back(c)
    since = f' since {clock_time(z["since"], now)}' if z["since"] else ""
    after = f'It sleeps after {_hours(z["hours"])} without use.'
    if held:
        kind, state, text = "waiting", "On" if z["on"] else "On all the time", "Your archive is paused, so nothing wakes it until you " \
            f'resume it. {after if z["on"] else "After that its chain node does not sleep."}'
    elif not z["on"] and "wake" in z["actions"]:
        kind, state, text = "needs_attention", "Off", "Auto-pause is off and your chain node is off too, so nothing starts it by itself."
    elif not z["on"]:
        kind, state, text = "running", "On all the time", "Your chain node does not sleep. Blocks are produced without a break."
    else:
        kind, state = {"awake": ("running", "Awake"), "asleep": ("running", f"Sleeping{since}"), "waking": ("updating", "Waking up"),
                       "failed": ("needs_attention", "Did not wake up")}.get(z["state"], ("running", "On"))
        text = {"asleep": f"It wakes by itself when somebody needs it, which can take a few minutes. {after}",
                "waking": "This can take a few minutes. What was asked waits, and nothing is lost."}.get(z["state"], after)
    if z["on"] and not held and z["why_awake"]:
        text += f' Awake now because: {"; ".join(z["why_awake"])}.'
    if z["on"] and z["saved_usd"]:
        text += f' Saved this month: about US${z["saved_usd"]:,.2f}.'
    can = z["actions"]
    wake = _button(f"/acts/{cl.NAP_WAKE}/{dep}", "Wake now", csrf, bid="nap-wake", off=busy) if "wake" in can else ""
    form = _nap_form(dep, z, csrf, off=busy) if {"on", "hours"} & set(can) else ""
    off = (_button(f"/acts/{cl.NAP_OFF}/{dep}", "Keep it on all the time", csrf, bid="nap-off", off=busy, quiet=True)
           if "off" in can else "")
    return (f'<h2 id="auto-pause" tabindex="-1">Auto-pause</h2>{problem(z["problem"]) if z["problem"] and not held else ""}'
            f'<ul class="disks"><li class="disk">{mark(kind)}<div><h3>Your chain node when nobody uses it</h3><p class="hint">{e(text)}</p></div>'
            f'<p class="status">{e(state)}</p><div class="act">{wake}{form}{off}</div></li></ul>{nap_choice(z["hours"], z["on"])}')


def nap_facts(dep: str, z: dict, hours: int) -> tuple[str, list]:
    if z["on"]:
        return f"Let {dep} sleep after {_hours(hours)}", [
            ("What changes", f"The chain node sleeps after {_hours(hours)} without use, instead of {_hours(z['hours'])}.")]
    return f"Let {dep} sleep when nobody uses it", [
        ("What happens", f"After {_hours(hours)} without use your chain node is stopped, so it costs less. When somebody saves a file, "
                         "opens the console or asks to join, it starts again by itself."),
        ("What you notice", ["Waking can take a few minutes. The page says so while you wait.", "No blocks are made while it sleeps.",
                             "Files can be opened while it sleeps.",
                             "What you approved waits until it is awake. It is never lost."]),
        *([] if z["installed"] else [("What is made", "A small private service in your Google project that may look at, start and stop "
                                      "this one machine, a job that asks it every ten minutes, and a private bucket for its notes.")]),
        ("When it stays awake", "While something runs: an update, a copy, or something you approved. Never with a second validator."),
        ("Your Pause button", "It works as before, and it wins: an archive you paused stays paused until you resume it."),
        ("Can it be undone?", "Yes. You can choose Keep it on all the time here whenever you like.")]


def _nap_first(c: dict, rows: list) -> list:
    """In the sheet of an install that makes auto-pause: it is on from the start, and the choice is the person's. Not when it is tried
    again, because the switch may have been set since, nor when an older service would keep it off."""
    if any(s["update"] for s in c["services"]):
        return []
    return [("Your chain node when nobody uses it", [
        f"It is set up to sleep after {_hours(cl.NAP_HOURS)} without use. {SLEEPS}",
        f"Or keep it on all the time. {STAYS_ON}",
        "Both are good choices. The switch is on this page, under Auto-pause, as soon as it is installed and before the first sleep."])
        ] if any(s["id"] == "auto-pause" and "install" in s["actions"] for s in rows) else []


def automatic_facts(dep: str) -> tuple[str, list]:
    return f"Update {dep} automatically", [
        ("What happens", "Once a day, while this computer is on, the Archivist looks for a new release and installs it for all "
                         "your services."),
        ("What it leaves to you", ["A release without a valid signature.", "A release that changes how things work, or that "
                                   "writes to your chain.", "A chain upgrade."]),
        ("If something goes wrong", "The old version keeps running. The rest stays as it is, and this page tells you."),
        ("Cost", "The same as when you update yourself."),
        ("Can it be undone?", "Yes. You can turn it off here at any time. Updates already installed stay.")]


def deployment_parts(dep: str, r: cl.Reading, *, csrf: str, busy: bool, job, log: int, now: float,
                     copies: Optional[cl.Reading] = None, looking: bool = False,
                     missed: bool = False) -> tuple[list[tuple[str, str]], str]:
    """`copies`: the reading of the disks; None where there is no such section. `looking`, `missed`: see `_now`."""
    c = r.record
    copying = _copying(copies.record) if copies else None
    busy = busy or bool(c and c["now"]) or bool(copying)
    stale = ""
    if c and r.error:
        stale = ('<p class="notice">This could not be read again just now. What you see is from '
                 f'{e(ago(datetime.fromtimestamp(r.at, tz=timezone.utc).isoformat(), now))}.</p>')
    sub, console, power, line = [], "", "", ""
    if c:
        held_back = cl.held_back(c)
        usd = c["pause"]["paused_usd"] if held_back else c["monthly_usd"]
        cost = ((money(usd) if held_back else money_to_come(usd, *cl.ready(c))) + (" (estimated)" if usd else "")
                if usd is not None else "Cost not known yet")
        if held_back and c["pause"]["state"] != "paused":        # half way: it costs neither the one nor the other
            cost = ""
        sub = [x for x in (c["project"], region(c["region"]), cost, c["account"]) if x]
        if c["pause"] and c["pause"]["state"] == "running" and c["pause"]["actions"]:
            power = _power(dep, c["pause"], csrf=csrf, busy=busy)          # paused: the button is in the banner under this
            line = f'<p class="hint power-line">{e(_power_line(c["pause"]))}</p>'
        if c["console_url"] and not held_back:
            console = (f'<a class="button quiet" id="console" href="{e(c["console_url"])}" target="_blank" '
                       'rel="noopener noreferrer">Open custodian console<span class="vh"> in a new tab</span></a>')
    head = (f'<div class="bar"><h1>{e(dep)}</h1><div class="head-acts">{console}{power}</div></div>'
            f'<p class="sub">{" · ".join(e(x) for x in sub)}</p>{line}{stale}')
    panel, say = _now(dep, c, csrf=csrf, busy=busy, job=job, error=r.error, copying=copying, now=now,
                      looking=looking, missed=missed, chain_down=_chain_down(c, copies))
    parts = [("head", head), ("now", panel)]
    if c:
        parts.append(("list-h", "<h2>Services</h2>"))
        first = next((s["id"] for s in c["services"] if s["status"] == "waiting"), None)
        parts += [(f'row-{s["id"]}', f'<div id="s-{e(s["id"])}" tabindex="-1">'
                                     f'{_row(dep, s, csrf=csrf, busy=busy, name_wait=s["id"] == first, now=c["now"])}</div>')
                  for s in c["services"]]
        ending = finish_part(dep, c, csrf=csrf, busy=busy)
        if ending:
            parts.append(("finish", ending))
        more = ideas.next_part(dep, c, copies)
        if more:
            parts.append(("next", more))
        # updates are offered once all is installed and runs; one that is on can always be seen, and turned off
        whole = not cl.held_back(c) and all(s["status"] not in ("not_installed", "waiting", "installing") for s in c["services"] if s["id"] != cl.ROOM)
        if c["updates"] and (whole or c["updates"]["automatic"]):
            parts.append(("updates", updates_part(dep, c, csrf=csrf, busy=busy)))
        # the choice stands there from the moment the archive has the service, so before the chain node's first sleep
        if c["auto_pause"] and (whole or c["auto_pause"]["installed"]):
            parts.append(("auto-pause", nap_part(dep, c, csrf=csrf, busy=busy, now=now)))
        if copies is not None:
            parts.append(("copies", copies_part(dep, copies, csrf=csrf, busy=busy or cl.held_back(c), now=now)))
        items = "".join(f'<li{"" if a["ok"] else " class=" + chr(34) + "bad" + chr(34)}><time datetime="{e(a["at"])}">'
                        f'{e(clock_time(a["at"], now))}</time> <span>{"" if a["ok"] else "Problem: "}{e(a["text"])}</span></li>'
                        for a in c["activity"])
        parts.append(("activity", "<h2>Recent activity</h2>" + (f'<ol class="activity">{items}</ol>' if items else
                                                                '<p class="hint">Nothing has happened yet.</p>')))
    # never what a command printed: anyone on this computer can read this page. front.js asks for it with the session
    why = f'<p>The last read failed:</p>{_gated(f"/acts/details/{dep}", "", "why-text")}' if r.error else ""
    out = (f'<p>The last thing this page ran:</p><pre class="m log" tabindex="0" id="job-log" data-log="{e(dep)}" '
           f'data-size="{log}">Reading it.</pre>' if log else "")
    parts.append(("details", f'<details id="d-page"><summary>Details: commands and logs</summary>'
                             f'{why}{out or "<p>This page has not run a command for this deployment yet.</p>"}</details>'))
    return parts, say


# ── the confirm sheet and the one-time link ────────────────────────────────────────────────────────────

def facts(rows: list) -> str:
    out = []
    for label, value in rows:
        v = f'<ul>{"".join(f"<li>{e(x)}</li>" for x in value)}</ul>' if isinstance(value, list) else f"<p>{e(value)}</p>"
        out.append(f"<dt>{e(label)}</dt><dd>{v}</dd>")
    return f'<dl class="facts">{"".join(out)}</dl>'


def local_sign_in_page(ui: str = "arann ui") -> str:
    """front.js takes the token from the address, clears the address, and posts it. Nothing here shows it."""
    return ('<div class="front"><h1>Opening the Archivist</h1><p id="local-status" role="status" aria-live="polite">One '
            'moment.</p><noscript><p class="notice">This page needs JavaScript to open.</p></noscript>'
            f'<div id="local-again" hidden><p>Run this in your terminal to get a new link:</p>{_copy(ui)}</div></div>')


# ── what a sheet says ──────────────────────────────────────────────────────────────────────────────────

def _full(text: str) -> str:
    """One full stop, whether or not the installer's own words end with one."""
    return text.rstrip(". ") + "."


def _moves(rows: list[dict]) -> tuple[list, list]:
    """(what an update moves, what to know first). The Archivist itself goes first, so it is said first."""
    if any(s["update"] is None for s in rows):
        raise ValueError("what this update moves could not be read")
    first = next((s["update"]["archivist"] for s in rows if s["update"]["archivist"]), None)
    out = [f'The Archivist on this computer moves from {first["from"]} to {first["to"]} first.'] if first else []
    out += [f'{s["name"]} moves from {s["version"] or "?"} to {s["latest"] or "the new version"}.' for s in rows]
    know = [words for key, words in (
        ("breaking", "Some things work differently after this release. Read its release notes first."),
        ("chain_write", "It writes to your chain. What is written there stays."),
        ("migrations", "It changes how your archive's records are stored, and moves them to the new form."))
        if any(s["update"][key] for s in rows)]
    return out, ([("Know first", know)] if know else [])


def _stays(rows: list[dict]) -> str:
    """What going back to the version before leaves as it is after an update, or ""."""
    first = next((s["update"]["archivist"] for s in rows if s["update"]["archivist"]), None)
    out = [f'The Archivist stays on {first["to"]}.'] if first else []
    if any(s["update"]["migrations"] for s in rows):
        out.append("Records already moved to the new form stay in it.")
    if any(s["update"]["chain_write"] for s in rows):
        out.append("What was written to your chain stays.")
    return " ".join(out)


def _chain_plan(s: dict, where: str) -> tuple[str, list]:
    """The two sheets of a chain upgrade. Whatever the record's own `reversible` says: new rules are for good."""
    cost = [("Cost", money(s["monthly_usd"]) + ". This is an estimate; Google bills your project.")] if s["monthly_usd"] is not None else []
    makes = [("What it makes", s["makes"])] if s["makes"] else []
    if not s["makes"] and not cost:
        cost = [("Cost", "Not known yet.")]
    if s["stage"] == "prepare":
        return "Prepare the chain upgrade", [
            ("What happens", ["It builds the new version in your Google project, on a temporary computer that is deleted "
                              "afterwards.", "It tries the new version on a copy of your chain.",
                              "It files the new version's source and record in your archive's own books."]),
            ("Your chain", "It keeps running and is not changed. The upgrade itself is a separate step, with its own button."),
            *makes, ("Where", where), *cost,
            ("Can it be undone?", "Yes. Your chain stays as it is. What was filed in your archive's books stays there.")]
    return "Chain upgrade ready", [
        ("What changes", f'Your chain moves from {s["version"] or "its version now"} to {s["latest"] or "the new version"}.'),
        ("What happens", ["Your chain pauses for a few minutes while its program is replaced.",
                          "Then the new rules are put on the chain, signed with your archive's own key."]),
        ("Can it be undone?", "No. Once the new rules are on the chain, this cannot be undone."), *makes, *cost]


def _total(rows: list[dict]) -> str:
    known = [s["monthly_usd"] for s in rows if s["monthly_usd"] is not None]
    if not known:
        return "Not known yet"
    unknown = len(rows) - len(known)
    return money(sum(known)) + (f", and {count(unknown, 'service')} whose cost is not known yet" if unknown else "")


def plan(dep: str, c: dict, verb: str, sid: str) -> tuple[str, list]:
    """(title, facts) for one action, from the checklist alone. ValueError when it is not on offer."""
    where = f'{c["project"] or "your Google project"}{", " + region(c["region"]) if c["region"] else ""}'
    if sid == "all":
        rows = {"install": cl.installs, "update": cl.updates}.get(verb, lambda _c: [])(c)
        if verb == "update" and not rows and c["archivist"]:
            _, know = _moves([{"update": c["archivist"], "name": "", "version": None, "latest": None}])
            to = c["archivist"]["archivist"]
            return "Update the Archivist", [
                ("What changes", [f'The Archivist on this computer moves from {to["from"]} to {to["to"]}.',
                                  "No service changes: this release has nothing new for them."]), *know,
                ("Cost", "Free. Nothing is added to your Google project."),
                ("If something goes wrong", "The Archivist goes back to the version it was. Your archive is not touched.")]
        if not rows:
            raise ValueError("there is nothing left to do")
        if verb == "install":
            turns = [s["name"] for s in rows if s["status"] == "your_turn"]
            fixed = [s["name"] for s in rows if not s["reversible"]]
            if not any(map(cl.can_start, rows)):
                raise ValueError("nothing can be installed until the step before it is done")
            no = [s["name"] for s in cl.blocked(c)]
            return "Install all", [
                ("What it makes", [f'{s["name"]}: {_full("; ".join(m.rstrip(". ") for m in s["makes"]) or s["what"])} '
                                   f'{money(s["monthly_usd"])}.' for s in rows]),
                *([("Left out", f'{", ".join(no)}. The page says why.')] if no else []),
                *_nap_first(c, rows),
                ("Where", where), ("Cost", _total(rows) + ". This is an estimate; Google bills your project."),
                ("Can it be undone?", f'Not all of it. Once made, these stay: {", ".join(fixed)}.' if fixed else "Yes."),
                ("Your part", "It goes in order and stops when a step needs you"
                 + (f': {", ".join(turns)}.' if turns else "."))]
        changes, know = _moves(rows)
        fixed = [s["name"] for s in rows if not s["update"]["reversible"]]
        return "Update all", [
            ("What changes", changes), *know,
            ("Cost", _total(rows) + " for these services. This is an estimate."),
            ("Can it be undone?", f'Not for {", ".join(fixed)}. You can go back to the version before for the others. {_stays(rows)}'.strip()
             if fixed else f"Only the services go back, one at a time. {_stays(rows)}" if _stays(rows) else
             "Yes. You can go back to the version before, one service at a time."),
            ("If something goes wrong", "It stops at the first service with a problem and leaves the rest as they are.")]
    s = cl.service(c, sid)
    if s is None or verb not in s["actions"] or verb == "open":
        raise ValueError("that is not on offer any more")
    name, real = s["name"], s["retry"] if verb == "retry" else verb
    title = {"install": f"Install {name}", "update": f"Update {name}", "rollback": f"Go back a version of {name}"}[real]
    if sid == cl.CHAIN_UPGRADE:
        title, said = _chain_plan(s, where)
        if verb == "retry":
            title = f'Try again: {"prepare the chain upgrade" if s["stage"] == "prepare" else "upgrade your chain"}'
        return title, said
    if verb == "retry":
        title = f"Try again: {title[0].lower() + title[1:]}"
    cost = ("Cost", money(s["monthly_usd"]) + ". This is an estimate; Google bills your project.")
    if sid == cl.ROOM:
        return title, [("What it is", s["what"]), ("What it makes", s["makes"] or "Not listed."), ("Where", "This computer."),
                       ("Cost", "Free. Nothing is added to your Google project."),
                       ("Can it be undone?", "Your archive does not change. The Archivist cannot remove the Reading Room for you.")]
    lacks = verb == "retry" and real == "install" and s["problem"] and cl.INCOMPLETE in s["problem"]["what"]
    if lacks:                                                # it runs: its whole list, and what all of it costs, would mislead
        return f"Complete {name}", [
            ("What is missing", s["problem"]["what"].split(cl.INCOMPLETE, 1)[1].strip(" ()") or "Something it should have."),
            ("What happens", "What is missing is added. What it already has stays and keeps working."), ("Where", where),
            ("Cost", "The same as now, apart from any amount named above."),
            ("Can it be undone?", "Yes." if s["reversible"] else "No. Once it is made, it stays.")]
    if real == "install":
        return title, [("What it is", s["what"]), *_nap_first(c, [s]), ("What it makes", s["makes"] or "Not listed."), ("Where", where), cost,
                       ("Can it be undone?", "Yes." if s["reversible"] else "No. Once it is made, it stays.")]
    if real == "update":
        changes, know = _moves([s])
        stays = _stays([s])
        back = ("No. There is no way back to the version it runs now." if not s["update"]["reversible"] else
                f"Only {name} goes back to the version it runs now. {stays}" if stays else
                f"Yes. You can take {name} back to the version it runs now.")
        return title, [("What changes", changes if len(changes) > 1 else changes[0]), *know, cost, ("Can it be undone?", back)]
    return title, [("What changes", f'{name} goes back to the version it ran before {s["version"] or "this one"}.'), cost,
                   ("Can it be undone?", "Yes. You can update it again.")]


_STOPS = {"vm": "The chain node. No new records can be written.", "run": "The services people reach. Nobody can open a file "
          "or ask to join.", "appengine": "The index and the websites, your custodian console with them.",
          "scheduler": "The check for new requests, which runs every minute.",
          "connector": "The private connection between your services. It is removed, and made again just as it was."}
_ORDER = ("vm", "run", "appengine", "scheduler", "connector")


def power_facts(dep: str, verb: str, plan_: dict) -> tuple[str, list]:
    """The sheet of Pause archive or Resume archive, from the installer's own plan."""
    keeps, saves = plan_["keeps_usd"], plan_["saves_usd"]
    known = keeps is not None and saves is not None
    est = "This is an estimate; Google bills your project."
    if verb == "resume":
        return f"Resume {dep}", [
            ("What starts", ["The chain node first, then every service that was running before."]),
            ("Cost", f"{money(keeps + saves)} again. {est}" if known else f"What it cost before you paused it. {est}"),
            ("How long it takes", "Usually a few minutes. The page shows each step, and checks that every service answers."),
            ("Can it be undone?", "Yes. You can pause it again at any time.")]
    n = plan_["validators"]
    first = (f"Your chain is run by {n} computers. Stopping this one can hold up new records for all of them." if n and n > 1 else
             "How many computers run your chain could not be read. If there are others, stopping this one can hold up new "
             "records for all of them." if n is None and "vm" in plan_["kinds"] else "")
    return f"Pause {dep}", [
        *([("Know first", first)] if first else []),
        ("What stops", [_STOPS[k] for k in _ORDER if k in plan_["kinds"]] or "What runs in your Google project."),
        ("What is kept", "Everything: your files, your records, the disks, your keys and your settings. None of it is deleted."),
        ("What still costs", f"{money(keeps)}, for the disks and stored files. Running, it is "
         f"{money(keeps + saves)[0].lower()}{money(keeps + saves)[1:]}. {est}" if known else f"The disks and stored files. {est}"),
        ("Resuming takes", "Usually a few minutes."),
        ("Can it be undone?", "Yes. Resume archive starts everything again.")]


def copy_facts(d: dict, k: dict) -> tuple[str, list]:
    """The sheet of one copy onto one disk."""
    cost = (f'About US${max(k["cost_usd_estimate"], 0.01):,.2f}, once. This is an estimate; Google charges for what is downloaded.'
            if k["cost_usd_estimate"] else "Google charges a little for what is downloaded. Only what is new is copied.")
    return f'Copy onto {d["label"]}', [
        ("Know first", k["before_yes"]),
        ("What happens", "It copies what is new in your archive onto this disk, and checks it."),
        ("Your archive", "It is only read, and nothing in it changes. While the chain is stopped, nobody can add to it. After that "
                         "it works as usual."),
        ("On the disk", "What is already there stays. The disk is not erased."),
        ("Cost", cost),
        ("Meanwhile", ["Keep the disk connected and this computer awake.",
                       "Installing, updating and pausing wait until the copy is done."]),
        ("If it is cut off", "Nothing is lost. Copy again, and it carries on from where it stopped.")]


def new_facts(name: str, project: str, region_id: str) -> list:
    return [("What it makes", f"A deployment called {name}, for the Google project {project}."),
            ("Where", f"{region(region_id)} ({region_id}). The region cannot be changed later."),
            ("Cost", "This step installs no service. Each service shows its own cost before you install it."),
            ("Can it be undone?", "This page cannot remove a deployment once it is made.")]
