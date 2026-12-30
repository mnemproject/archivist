"""Server-rendered HTML for the chain console. Every value goes through `e()` (html.escape); nothing
from a deployment file, a node or a tap record is ever written raw into a page.

The layout borrows the shape of the old App Engine dev server admin console: a fixed left nav of
one-word sections, dense plain tables, a drill-down from a list to one record (with its raw JSON), and
plain forms. Colours and type are mnem's own.
"""
from __future__ import annotations

import html
import json
import re
import shlex
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from .services import arann_bin

# (section, path, built?, the PR that brings it)
NAV = [
    # minimal (2026-12-07): the Archivist's UI says what runs where and links to the custodian console, which is
    # where the custodian works; the other pages stay reachable by address while they move to the console
    # 2026-12-27: Home and a deployment's checklist (front.py) come first; what runs on this computer is one group,
    # folded away until it is opened or one of its pages is
    ("", [("Home", "/", True, None)]),
    ("On this computer", [("Overview", "/overview", True, None), ("Services", "/services", True, None),
                          ("Updates", "/updates", True, None), ("Chains", "/chains", True, None),
                          ("Backups", "/backups", True, None), ("Sudo", "/sudo", True, None)]),
]

SOON = {
    "codebooks": ("Codebooks", "F4",
                  "For each codebook, the publication pipeline: metarium → GitHub → IPFS / Cloud Run / "
                  "App Engine / local, with the version at each stage."),
    "domains": ("Domains", "F7", "Linked domains and their DNS, through a Cloudflare API token."),
    "mail": ("Mail", "F8", "Mail sent through Google Workspace with gmail.send."),
    "cloud": ("Google Cloud", "F9",
              "Connect a Google Cloud project; the custodian console is then installed there for you."),
}


#: The mnem logo at the foot of every page: the word made from one rope, the drawing mnem.com uses (static/mnem.svg).
#: The page points at the file's drawing instead of loading it as a picture, so it takes the page's text colour in
#: light and dark.
MNEM_LOGO = ('<a class="mnem" href="https://mnem.com/" target="_blank" rel="noopener noreferrer" aria-label="mnem" '
             'title="mnem.com, opens in a new tab"><svg viewBox="-1 9 366.8 104" aria-hidden="true">'
             '<use href="/static/mnem.svg#mnem"/></svg></a>')


def e(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _clip(v, n: int = 80) -> str:
    s = "" if v is None else str(v)
    return s if len(s) <= n else s[: n - 1] + "…"


def num(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:,}"
    return e(v)


def age(s) -> str:
    if s is None:
        return "—"
    return f"{s} s ago" if s < 120 else f"{s // 60} min ago"


def _card_badge(g: dict, ok: bool) -> str:
    if g.get("paused") and g.get("drift"):
        return '<span class="st st-degraded">partly paused</span>'
    return badge("paused" if g.get("paused") else "up" if ok else "degraded")


def badge(status: Optional[str]) -> str:
    s = status or "unknown"
    return f'<span class="st st-{e(s)}">{e(s)}</span>'


def chain_href(key: str) -> str:
    return "/chains/" + quote(key, safe="")


def short(addr: Optional[str]) -> str:
    a = addr or ""
    return a if len(a) <= 14 else a[:6] + "…" + a[-6:]


def who_bar(who: Optional[str], csrf: str, *, available: bool = True) -> str:
    """The header's sign-in state, shown only where acts exist (Services, the chain pages, a sheet). It is
    server-rendered knowing who is signed in only on /acts/ pages (the cookie's path); elsewhere console.js
    asks /acts/whoami and swaps the two spans."""
    signed = (f'<span class="who" id="who-in"{"" if who else " hidden"}>signed in: <span class="m" id="who-addr" '
              f'title="{e(who or "")}">{e(short(who))}</span> (browser wallet) <form method="post" action="/acts/signout" '
              f'class="inline"><input type="hidden" name="csrf" value="{e(csrf)}"><button type="submit" '
              f'class="link">sign out</button></form></span>')
    anon = (f'<span class="who" id="who-out"{" hidden" if who else ""}><a href="/signin">Sign in with your '
            'wallet</a> to start or stop this archive\'s services.</span>')
    return signed + anon


def link_session(csrf: str) -> str:
    """How to end what `arann ui` opened. console.js shows it to a browser that has such a session."""
    return ('<div class="hint" id="link-out" hidden>This browser was signed in from your terminal. '
            f'<form method="post" action="/acts/signout" class="inline"><input type="hidden" name="csrf" value="{e(csrf)}">'
            '<button type="submit" class="link">Sign out</button></form></div>')


def update_banner(waiting: list[dict]) -> str:
    """One line on every page while an update waits for the person (S6 U6): `waiting` is [{name, current,
    latest, behind}] from each deployment's last update check."""
    if not waiting:
        return ""
    each = "; ".join(f'{e(w["name"])}: {e(w["current"])} → {e(w["latest"])}'
                     + (f' ({e(", ".join(w["behind"]))})' if w.get("behind") else "") for w in waiting)
    return (f'<p class="banner notice" role="status"><b>An update is available</b> for {each}. '
            '<a href="/updates">Review it and choose whether to apply it →</a></p>')


def layout(title: str, active: str, body: str, *, snap: dict, csrf: str, who: Optional[str] = None,
           signin_available: bool = True, show_who: bool = False, banner: str = "", show_read: bool = True) -> str:
    nav = []
    for group, items in NAV:
        inside = any(href == active for _, href, _, _ in items)
        nav.append(f'<details class="nav-more"{" open" if inside else ""}><summary class="nav-group">{e(group)}'
                   '</summary><ul>' if group else "<ul>")
        for name, href, built, pr in items:
            cls = "on" if href == active else ("soon" if not built else "")
            hint = f' <span class="pr">{e(pr)}</span>' if pr else ""
            here = ' aria-current="page"' if href == active else ""
            nav.append(f'<li class="{cls}"><a href="{e(href)}"{here}>{e(name)}</a>{hint}</li>')
        nav.append("</ul></details>" if group else "</ul>")
    read = (f'<span class="read">read {e(snap.get("read_at"))} · <a href="?refresh=1">refresh</a></span>'
            if show_read else "")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="csrf" content="{e(csrf)}">
<title>{e(title)} · Archivist</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<script src="/static/theme.js"></script>
<link rel="stylesheet" href="/static/console.css">
<script src="/static/console.js" defer></script>
<script src="/static/front.js" defer></script>
</head><body>
<header><a class="brand" href="/">Archivist</a><span class="machine">{e(snap.get("machine"))}</span>
<span class="grow"></span>{who_bar(who, csrf, available=signin_available) if show_who else ""}
{read}</header>
<div class="wrap"><nav>{''.join(nav)}</nav><main>{banner}{body}</main></div>
<footer>{MNEM_LOGO}</footer>
</body></html>"""


def _chain_rows(chains: list[dict]) -> str:
    rows = []
    for c in chains:
        lag = "—" if c["finality_lag"] is None else str(c["finality_lag"])
        rows.append(
            f'<tr><td><a href="{e(chain_href(c["key"]))}">{e(c["name"])}</a></td>'
            f'<td>{e(", ".join(c["roles_here"]))}</td><td>{badge(c["status"])}</td>'
            f'<td class="n">{num(c["best"])}</td><td class="n">{num(c["finalized"])}</td>'
            f'<td class="n">{e(lag)}</td><td class="n">{num(c["peers"])}</td>'
            f'<td class="n">{len(c["nodes"])}</td><td class="m">{e((c["genesis"] or "")[:12])}</td>'
            f'<td class="d">{e(c["detail"])}</td></tr>')
    return "".join(rows)


_CHAIN_HEAD = ('<table class="grid"><thead><tr><th>Chain</th><th>Role here</th><th>Health</th><th class="n">Best</th>'
               '<th class="n">Finalized</th><th class="n">Lag</th><th class="n">Peers</th><th class="n">Nodes</th>'
               '<th>Genesis</th><th>Detail</th></tr></thead><tbody>')


def _notes(snap: dict, notice: str) -> str:
    note = f'<p class="notice">{e(notice)}</p>' if notice else ""
    if snap.get("problems"):
        note += ('<details class="notice"><summary>' + e(len(snap["problems"])) +
                 ' file(s) skipped</summary><ul>' + "".join(f"<li class=\"m\">{e(p)}</li>" for p in snap["problems"]) +
                 "</ul></details>")
    return note


def local_chains(snap: dict) -> list[dict]:
    return [c for c in snap["chains"] if c.get("local")]


def watched_chains(snap: dict) -> list[dict]:
    return [c for c in snap["chains"] if not c.get("local")]


def chains_page(snap: dict, *, csrf: str, notice: str = "") -> str:
    """THIS MACHINE: the chains that run here (a node of them, or an arann deployment of them). Chains this
    machine only watches are on their own page (`watching_page`)."""
    here = local_chains(snap)
    others = len(watched_chains(snap))
    body = f"""<h1>Chains on this machine</h1>{_notes(snap, notice)}
<p class="lede">The chains that run here: a node of them runs on this machine, or arann keeps a deployment of
them here. A chain is its genesis hash. Start and stop them on <a href="/services">Services</a>.</p>
{_CHAIN_HEAD}{_chain_rows(here) or '<tr><td colspan="10">No chain runs on this machine yet. Make one below.</td></tr>'}</tbody></table>
<p class="foot">{f'<a href="/watching">{others} other chain(s) you watch</a> · ' if others else ''}<a href="?retired=1">show retired deployments</a> · <a href="/api/snapshot">raw JSON</a></p>
<h2>Make a new chain</h2>
<p class="lede">A chain of your own begins with 24 words that only you hold. The console never makes or shows
them. In a terminal, run <code>arann begin &lt;name&gt;</code> (from this repo's <code>arann/</code>): it shows the
words once, asks you to write them down and confirm them, then makes the chain and starts its services. It
then appears here and on Services, with its own ports.</p>
<h2>Run a node of someone else's chain</h2>
<p class="lede">A full or archive node of a chain that runs elsewhere, on this machine, through
<code>arann node join</code>. It syncs from their network, never validates here, and gets its own ports, so
several chains can run side by side. A sheet shows exactly what will happen first; it needs a sign-in.</p>
<form method="post" action="/chains/node" class="plain">
<input type="hidden" name="csrf" value="{e(csrf)}">
<label>Name here <input name="name" required pattern="[a-z][a-z0-9\\-]{{0,40}}" placeholder="theirchain-node"></label>
<label>Chainspec <span class="opt">their RAW spec, an absolute path</span> <input name="spec" required placeholder="/path/to/spec.raw.json"></label>
<label>Their RPC <input name="rpc" required placeholder="wss://rpc.example.net"></label>
<label>Bootnode <input name="bootnode" required placeholder="/dns/node.example.net/tcp/30333"></label>
<label>Keeps <span><label><input type="radio" name="kind" value="archive" checked> every block and state (archive)</label>
<label><input type="radio" name="kind" value="full"> recent state only (full)</label></span></label>
<button type="submit">Prepare…</button></form>"""
    return body


def watching_page(snap: dict, *, csrf: str, notice: str = "") -> str:
    """WATCHING: chains this machine knows but does not run (the operator vault, the Archivist's deployment
    folders, the tapping shelf, the chains added here). Read through their public RPC only."""
    body = f"""<h1>Chains you watch</h1>{_notes(snap, notice)}
<p class="lede">Chains that run elsewhere and that this machine knows of: from the operator vault, the
Archivist's deployment folders, the tapping shelf, and the chains you add here. They are read through their
public RPC; nothing of them runs here. Tapped backups of them are on <a href="/backups">Backups</a>.</p>
{_CHAIN_HEAD}{_chain_rows(watched_chains(snap)) or '<tr><td colspan="10">None yet.</td></tr>'}</tbody></table>
<p class="foot"><a href="/chains">chains on this machine</a> · <a href="?retired=1">show retired deployments</a></p>
<h2>Watch a chain</h2>
<p class="lede">Adds the chain to this console's own list (<code>~/.mnem-archivist/console/chains.json</code>).
It reads the chain's public RPC; it starts no node and writes nothing to any chain.</p>
<form method="post" action="/chains/watch" class="plain">
<input type="hidden" name="csrf" value="{e(csrf)}">
<label>Name <input name="name" required pattern="[A-Za-z0-9][A-Za-z0-9._\\-]{{0,63}}" placeholder="mychain"></label>
<label>RPC endpoint <input name="rpc" required placeholder="wss://rpc.example.net"></label>
<label>Genesis hash <span class="opt">optional</span> <input name="genesis" placeholder="0x…"></label>
<label>inventory.md <span class="opt">optional, absolute path</span> <input name="inventory_md" placeholder="/path/to/chain-repo/ops/inventory.md"></label>
<button type="submit">Watch</button></form>"""
    return body


def chain_page(c: dict, *, csrf: str) -> str:
    eps = "".join(
        f'<tr><td class="m">{e(x["url"])}</td><td>{badge(x["status"])}</td><td class="n">{num(x["best"])}</td>'
        f'<td class="n">{num(x["finalized"])}</td><td class="n">{num(x["peers"])}</td>'
        f'<td>{e(x["spec_name"])} {e(x["spec_version"])}</td><td class="n">{e(age(x.get("age_s")))}</td>'
        f'<td class="d">{e(x["detail"])}</td></tr>'
        for x in c["endpoints"])
    deps = "".join(
        f'<tr><td>{e(d["name"])}</td><td class="m">{e(d["folder"])}</td><td>{e(d["source"])}</td><td>{e(d["role"])}</td>'
        f'<td>{e(d["mode"] or "")}</td><td class="d" title="{e(d["status"] or "")}">{e(_clip(d["status"]))}</td></tr>' for d in c["deployments"])
    nodes = _nodes_table(c["nodes"], with_chain=False)
    inv = c.get("inventory")
    inv_html = ""
    if inv:
        if inv["found"]:
            ifs = "".join("<tr>" + "".join(f"<td>{e(v)}</td>" for v in row.values()) + "</tr>"
                          for row in inv["interfaces"])
            head = "".join(f"<th>{e(k)}</th>" for k in (inv["interfaces"][0].keys() if inv["interfaces"] else []))
            inv_html = (f'<h2>Interfaces <span class="src">{e(inv["path"])}</span></h2>'
                        f'<table class="grid"><thead><tr>{head}</tr></thead><tbody>{ifs}</tbody></table>'
                        f'<p class="foot">Key custody: {inv["custody_rows"]} rows, kept in inventory.md and '
                        f'not shown here.</p>')
        else:
            inv_html = (f'<p class="notice">inventory.md could not be read at {e(inv["path"])} (missing, '
                        f'unreadable, or it resolves to another file). Stop watching and add it again to fix.</p>')
    forget = "".join(
        f'<form method="post" action="/chains/forget" class="inline">'
        f'<input type="hidden" name="csrf" value="{e(csrf)}">'
        f'<input type="hidden" name="name" value="{e(w)}">'
        f'<button type="submit">Stop watching {e(w)}</button> <span class="opt">forgets the watch entry here '
        f'only; touches no node and no chain</span></form>' for w in c.get("watch_names", []))
    ids = ", ".join(f'<span class="m" title="{e(i["address"])}">{e(short(i["address"]))}</span> ({e(i["from"])})'
                    for i in c.get("identities_here", [])) or "— <span class=\"opt\">no one here may sign in to act on this chain</span>"
    genesis = c["genesis"] or (f'{c.get("genesis_seen")} (seen on the node, not on record)'
                               if c.get("genesis_seen") else "—")
    raw = json.dumps({k: v for k, v in c.items() if k != "nodes"}, indent=2, default=str)
    back = ('<a href="/chains">Chains on this machine</a>' if c.get("local") else
            '<a href="/watching">Chains you watch</a>')
    return f"""<p class="crumb">{back} › {e(c["name"])}</p>
<h1>{e(c["name"])} {badge(c["status"])}</h1>
<table class="kv">
<tr><th>Genesis</th><td class="m">{e(genesis)}</td></tr>
<tr><th>Other names</th><td>{e(", ".join(n for n in c["names"] if n != c["name"]) or "—")}</td></tr>
<tr><th>Runtime</th><td>{e(c["spec_name"] or "—")} {e(c["spec_version"] or "")}</td></tr>
<tr><th>Best / finalized</th><td class="m">{num(c["best"])} / {num(c["finalized"])}
 (finality lag {e("—" if c["finality_lag"] is None else c["finality_lag"])})</td></tr>
<tr><th>Peers</th><td>{num(c["peers"])}</td></tr>
<tr><th>Role on this machine</th><td>{e(", ".join(c["roles_here"]))}</td></tr>
<tr><th>Identities here</th><td>{ids}</td></tr>
<tr><th>Shelf codes / series</th><td>{e(", ".join(c["codes"]) or "—")} / {e(", ".join(c["series"]) or "—")}</td></tr>
<tr><th>Cost</th><td>— <span class="opt">live cost arrives with the Google Cloud connection (F9)</span></td></tr>
</table>
{forget}
<h2>RPC endpoints</h2>
<table class="grid"><thead><tr><th>Endpoint</th><th>Health</th><th class="n">Best</th><th class="n">Finalized</th>
<th class="n">Peers</th><th>Runtime</th><th class="n">Read</th><th>Detail</th></tr></thead><tbody>{eps or '<tr><td colspan="8">No endpoint on record.</td></tr>'}</tbody></table>
<h2>Nodes</h2>{nodes}
{inv_html}
<h2>Deployments on this chain</h2>
<table class="grid"><thead><tr><th>Name</th><th>Folder</th><th>Where recorded</th><th>Role</th><th>Mode</th><th>Status</th></tr></thead>
<tbody>{deps or '<tr><td colspan="6">None on this machine.</td></tr>'}</tbody></table>
<details class="raw"><summary>Raw record</summary><pre>{e(raw)}</pre></details>"""


def _nodes_table(nodes: list[dict], *, with_chain: bool) -> str:
    rows = []
    for n in nodes:
        chain = (f'<td><a href="{e(chain_href(n["chain_key"]))}">{e(n["chain"])}</a></td>' if with_chain else "")
        st = badge(n["status"]) if n["status"] in ("up", "down", "degraded", "unknown") else e(n["status"])
        rows.append(f'<tr>{chain}<td class="m">{e(n["name"])}</td><td>{e(n["kind"])}</td><td>{e(n["role"])}</td>'
                    f'<td>{e(n["where"])}</td><td>{st}</td><td class="n">{num(n["height"])}</td>'
                    f'<td class="d">{e(n.get("detail", ""))}</td></tr>')
    head = "<th>Chain</th>" if with_chain else ""
    return (f'<table class="grid"><thead><tr>{head}<th>Node</th><th>From</th><th>Role</th><th>Where</th>'
            f'<th>Status</th><th class="n">Height</th><th>Detail</th></tr></thead><tbody>'
            f'{"".join(rows) or "<tr><td colspan=8>No nodes known.</td></tr>"}</tbody></table>')


def nodes_page(snap: dict) -> str:
    nodes = [n for c in local_chains(snap) for n in c["nodes"]]
    return f"""<h1>Nodes</h1>
<p class="lede">The nodes of the chains on this machine: node processes running here, every RPC endpoint the
console reads for them, and rows from their inventory.md. The nodes of a chain you only watch are on that
chain's own page (<a href="/watching">Chains you watch</a>). The console never logs in to a node.</p>
{_nodes_table(nodes, with_chain=True)}"""


def backups_page(snap: dict) -> str:
    heads = "".join(
        f'<li><b>{e(b["series_id"])}</b> ({e(b["chain_name"] or b["chain_code"])}): {e(b["headline"])}</li>'
        for b in snap["backups"])
    rows = []
    for b in snap["backups"]:
        chain = (f'<a href="{e(chain_href(b["chain_key"]))}">{e(b["chain_name"])}</a>' if b["chain_key"] and b["chain_name"]
                 else e(b["chain_code"]))
        r = b["running"]
        now = "—"
        if r:
            d, t = (r.get("done") or {}), (r.get("total") or {})
            now = f'{e(r["tap_id"])} {e(r["phase"])} {num(d.get("objects"))}/{num(t.get("objects"))}'
            if r["stalled"]:
                now += " (stalled)"
        rows.append(f'<tr><td class="m">{e(b["series_id"])}</td><td>{chain}</td><td>{e(b["site"] or "")}</td>'
                    f'<td class="m">{e(b["last_tap"] or "—")}</td><td>{e(b["last_finished_at"] or "—")}</td>'
                    f'<td class="n">{num(b["blocks_to"])}</td><td class="n">{num(b["chain_finalized"])}</td>'
                    f'<td class="n">{num(b["lag_blocks"])}</td><td class="n">{b["channels"]}</td>'
                    f'<td>{now}</td><td>{e(b["watcher"])}</td></tr>')
    units = "".join(
        f'<tr><td class="m">{e(k)}</td><td>{"running" if v.get("running") else ("loaded" if v.get("loaded") else "")}</td>'
        f'<td class="n">{e(v.get("last_exit") if v.get("last_exit") is not None else "—")}</td></tr>'
        for k, v in sorted(snap.get("units", {}).items()))
    return f"""<h1>Backups</h1>
<ul class="headlines">{heads or '<li>This machine holds no disk series yet.</li>'}</ul>
<p class="lede">Tapping copies each chain onto series of hard disks. The frontier is the last block a
series holds; lag is the chain's finalized block minus that. The shelf watcher notices a disk being
connected; the tap itself is run with <code>ops/shelf.py tap</code>.</p>
<table class="grid"><thead><tr><th>Series</th><th>Chain</th><th>Site</th><th>Last tap</th><th>Finished</th>
<th class="n">Frontier</th><th class="n">Finalized</th><th class="n">Lag (blocks)</th><th class="n">Channels</th>
<th>Now</th><th>Watcher</th></tr></thead><tbody>{''.join(rows) or '<tr><td colspan="11">No series.</td></tr>'}</tbody></table>
<h2>Supervised units on this machine</h2>
<table class="grid"><thead><tr><th>Label</th><th>State</th><th class="n">Last exit</th></tr></thead>
<tbody>{units or '<tr><td colspan="3">None loaded (or not macOS).</td></tr>'}</tbody></table>"""


def soon_page(slug: str) -> Optional[str]:
    if slug not in SOON:
        return None
    title, pr, what = SOON[slug]
    return (f'<h1>{e(title)} <span class="pr">{e(pr)}</span></h1><p class="lede">{e(what)}</p>'
            f'<p>Not built yet. It comes in {e(pr)} of the chain console plan '
            f'(<code>docs/chain-console-plan.md</code>).</p>')


# ── the Sudo tab (decision 11, SU2) ─────────────────────────────────────────────────────────────────────────

#: the folder of the Archivist that runs this page
ROOT = Path(__file__).resolve().parents[4]
_ARANN = re.compile(r"(^|&& )arann (?=[a-z])")


def runnable(text: str, arann: Optional[str] = None) -> str:
    """The command as this computer's terminal can run it. A person who unzipped the Archivist has no `arann` on their PATH,
    so it is named by where it is; a word alone would be "command not found", or another copy's."""
    where = arann or arann_bin(repo_root=str(ROOT))
    return _ARANN.sub(lambda m: f"{m[1]}{shlex.quote(where)} ", text) if where else text


def _copy(text: str) -> str:
    """A command to run in the person's own terminal, with a copy button (console.js)."""
    text = runnable(text)
    return (f'<div class="copy"><pre class="m">{e(text)}</pre><button type="button" class="secondary" '
            f'data-copy="{e(text)}">Copy</button></div>')


def _act_rows(rows: list[dict]) -> str:
    out = []
    for r in rows:
        asked = "the Archivist (you)" if r["by"] == "archivist" else f"a custodian console ({r['by']})"
        if r["tool"]:
            asked += f", {r['tool']}"
        if r["request"]:
            asked += f", request {r['request']}"
        state = r["status"]
        if state == "signing":
            state = "may have landed: check the chain" if r["stale"] else f"being signed ({(r['claim'] or {}).get('by')})"
        if r["bad"]:
            state += "; the Archivist does not sign it"
        when = r["created_at"] + (f" · decided {r['decided_at']}" if r["decided_at"] else "")
        out.append(f'<tr><td><a href="{e(r["href"])}">{e(r["title"])}</a></td><td>{e(asked)}</td>'
                   f'<td class="m">{e(when)}</td><td>{e(state)}</td><td class="m">{e(r["id"])}</td></tr>')
    return "".join(out)


_ACT_HEAD = ('<table class="grid"><thead><tr><th>Act</th><th>Who asked</th><th>When</th><th>State</th><th>Id</th>'
             '</tr></thead><tbody>')


def sudo_page(rows: list[dict], *, available: bool, notice: str = "") -> str:
    """Each archive on this machine: its setup steps, then its sudo acts. Read-only: signing is on an act's sheet."""
    note = f'<p class="notice">{e(notice)}</p>' if notice else ""
    head = ('<h1>Sudo</h1>' + note + '<p class="lede">The sudo key never runs in a service. When a custodian tool needs '
            'a sudo step, it parks the act here. You read its sheet and sign it, one act at a time: with Mnempass in '
            'this browser, or with your words in your own terminal. Your words are never typed into a page.</p>')
    if not available:
        head += ('<p class="notice">arann is not set up on this machine, so its archives cannot be read. Set '
                 '<code>$MNEM_ARANN</code> or put <code>arann</code> on PATH.</p>')
    if not rows:
        return head + "<p>No archive on this machine yet. Make one with <code>arann init</code>.</p>"
    parts = [head]
    for d in rows:
        parts.append(f'<h2 id="{e(d["name"])}">{e(d["name"])}</h2><h3>Setup</h3>')
        if d.get("setup_error"):
            parts.append(f'<p class="notice">The setup steps cannot be read now: {e(d["setup_error"])}</p>')
        if d.get("setup"):
            steps = "".join(
                f'<tr><td>{e(s["step"])}</td><td><span class="st st-{e(s["state"].replace(" ", "-"))}">'
                f'{e(s["state"])}</span></td>'
                f'<td><code>{e(s["command"])}</code></td><td class="d">{e(s["how"])}</td></tr>' for s in d["setup"])
            parts.append('<table class="grid"><thead><tr><th>Step</th><th>State</th><th>Command</th><th>How</th></tr>'
                         f'</thead><tbody>{steps}</tbody></table><p class="foot">Founding and the chain\'s genesis '
                         'use your words, so they run in your terminal only.</p>')
        if d.get("error"):
            parts.append(f'<p class="notice">The acts cannot be read: {e(d["error"])}</p>')
        parts.append("<h3>Parked by a custodian console</h3>")
        parts.append(f'{_ACT_HEAD}{_act_rows(d["parked"])}</tbody></table>' if d["parked"]
                     else "<p>Nothing is waiting.</p>")
        parts.append("<h3>Started on the Archivist</h3>")
        parts.append(f'{_ACT_HEAD}{_act_rows(d["archivist"])}</tbody></table>' if d["archivist"]
                     else "<p>None waiting. Upgrades, validator changes and key rotation start here: "
                          "<code>arann sudo upgrade|validator|set-key</code>.</p>")
        if d["decided"]:
            parts.append(f'<details><summary>Decided acts ({len(d["decided"])})</summary>{_ACT_HEAD}'
                         f'{_act_rows(d["decided"])}</tbody></table></details>')
    return "".join(parts)


def sudo_sheet_page(s: dict, *, csrf: str, notice: str = "") -> str:
    """One sudo act's sheet: what it does, who asked, whether it can be undone, then the two ways to sign it."""
    note = f'<p class="notice">{e(notice)}</p>' if notice else ""
    o = s["origin"]
    by = o.get("by")
    asked = "the Archivist (you)" if by == "archivist" else f"a custodian console, tool {o.get('tool') or '?'}"
    if o.get("run"):
        asked += f", run {o['run']}"
    if o.get("request"):
        asked += f", request {o['request']}"
    try:
        params = json.dumps(s["params"], indent=2, sort_keys=True, default=str)
    except (TypeError, ValueError):
        params = str(s["params"])
    rows = [("Call", f'<code>{e(s["call"])}</code>'),
            ("Wrapped", "in Sudo.sudo(…): a Root call" if s["sudo"] else "no: a plain call by the sudo account"),
            ("Parameters", f'<pre class="m">{e(params)}</pre>'),
            ("Signer", f'<span class="m">{e(s["signer"])}</span> (the chain\'s sudo address)'
             + ("" if not s.get("chain_sudo") else (" · the chain says the same" if s["chain_sudo"] == s["signer"]
                                                    else f' · <b>the chain\'s sudo now is {e(s["chain_sudo"])}</b>'))),
            ("Chain", f'{e(s["dep"])} · genesis <span class="m">{e(str(s["genesis"])[:18])}…</span>'),
            ("Asked by", e(asked)),
            ("Parked", e(s["rec"].get("created_at")))]
    if s["why"]:
        rows.append(("The console says" if by != "archivist" else "Why",
                     e(s["why"]) + (' <span class="d">(a console wrote this; it is not checked)</span>'
                                    if by != "archivist" else "")))
    rows.append(("Can it be undone?", ("Yes. " if s["reversible"] else "<b>No.</b> ") + e(s["undo"])))
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    body = [f'<h1>{e(s["title"])}</h1>{note}<table class="grid sheet">{table}</table>']
    status = s["status"]
    if s["refusal"]:
        body.append(f'<p class="notice">The Archivist will not sign this act: {e(s["refusal"])}. To clear it, run this '
                    f'in your terminal:</p>{_copy(s["refuse"])}')
        return "".join(body)
    if status not in ("parked", "signing"):
        rec = s["rec"]
        out = [f"This act is {e(status)}"]
        for k in ("decided_by", "decided_at", "tx_hash", "block", "error", "why"):
            if rec.get(k) not in (None, ""):
                out.append(f'{e(k)}: <span class="m">{e(rec[k])}</span>')
        body.append(f'<p class="notice">{" · ".join(out)}</p><p><a href="/sudo">Back to Sudo</a></p>')
        return "".join(body)
    if status == "signing":
        c = s["claim"] or {}
        if s["stale"]:
            body.append(f'<p class="notice">An earlier signing ({e(c.get("by"))}) stopped at {e(c.get("until"))}. It '
                        f'<b>may have landed: check the chain</b>. <code>{e(s["words"])}</code> checks the chain '
                        'before it signs again.</p>')
        else:
            body.append(f'<p class="notice">This act is being signed ({e(c.get("by"))}) until {e(c.get("until"))}. '
                        'Reload this page after that.</p>')
    if s["call"] == "Sudo.set_key":
        body.append('<p class="notice"><b>After this, only the new key can act as sudo. Make sure you hold it before '
                    'you sign.</b></p>')
    if status == "signing":
        body.append(f'<h3>Or with your words: run this in your terminal</h3>{_copy(s["words"])}'
                    '<p class="foot">It checks the chain before it signs again.</p>')
        return "".join(body)
    signin = (f'<p>Signing with Mnempass and refusing need a sign-in as one of this archive\'s identities: '
              f'<a href="/signin?next=/sudo/{e(s["dep"])}/{e(s["id"])}">sign in with your wallet</a>. Signing '
              'with your words in the terminal does not.</p>')
    body.append('<h2>Sign it</h2>' + signin)
    if s["available"]:
        body.append(
            f'<div id="sudo-sign" data-dep="{e(s["dep"])}" data-id="{e(s["id"])}" data-signer="{e(s["signer"])}">'
            '<p>With Mnempass, or any browser wallet that holds the sudo address. The Archivist builds the call itself; '
            'your wallet shows it, and you approve it there. The signature is checked before anything is sent.</p>'
            '<button type="button" id="sudo-sign-button">Sign with Mnempass</button>'
            '<p id="sudo-status" class="notice" role="status" aria-live="polite" hidden></p></div>')
    else:
        body.append('<p class="notice">Signing in the browser needs <code>substrate-interface</code>, which this console '
                    'runs without. Start it with arann\'s venv instead: '
                    '<code>services/arann/.venv/bin/python ops/console.py serve</code>.</p>')
    body.append(f'<h3>Or with your words: run this in your terminal</h3>{_copy(s["words"])}'
                '<p class="foot">It shows this sheet, asks for your words at a hidden prompt, and signs this act only. '
                'Never type your words into a web page.</p>')
    body.append(f'<h2>Refuse it</h2><form method="post" action="/sudo/{e(s["dep"])}/{e(s["id"])}/refuse" '
                f'class="inline"><input type="hidden" name="csrf" value="{e(csrf)}">'
                '<input type="text" name="why" maxlength="300" placeholder="why (optional)">'
                '<button type="submit" class="secondary">Refuse…</button></form>'
                '<p class="foot">Refusing signs nothing. It shows a sheet first, and needs the sign-in.</p>')
    return "".join(body)


def error_page(msg: str) -> str:
    return f'<h1>Not found</h1><p>{e(msg)}</p>'


def signin_page(identities: list[dict], *, available: bool, csrf: str, notice: str = "") -> str:
    """Pick one of this machine's own addresses; console.js asks a browser wallet to sign the console's challenge."""
    note = f'<p class="notice">{e(notice)}</p>' if notice else ""
    if not available:
        return (f'<h1>Sign in</h1>{note}{link_session(csrf)}<p class="notice">Sign-in checks an sr25519 signature, which needs '
                '<code>substrate-interface</code>. This console runs in a venv without it. Start it with arann\'s '
                'venv instead: <code>services/arann/.venv/bin/python ops/console.py serve</code>. Every read '
                'page works without signing in.</p>')
    rows = "".join(
        f'<tr><td class="m" title="{e(i["address"])}">{e(i["address"])}</td><td>{e(i["chain_name"])}</td>'
        f'<td>{e(i["deployment"])}</td><td>{e(i["from"])}</td>'
        f'<td><button type="button" data-signin="{e(i["address"])}">Sign in</button></td></tr>'
        for i in identities)
    return f"""<h1>Sign in</h1>{note}{link_session(csrf)}
<p class="lede">Sign in with an identity this machine holds, so the console knows who is confirming each act.
A browser wallet that holds the address (mnempass, Talisman, polkadot{{.js}}, SubWallet …) signs a one-time
sign-in text. The console checks the signature against the address
and never sees a key. A sign-in lasts until you sign out, the console restarts, 12 hours pass with no use,
or 24 hours in all.</p>
<p id="signin-status" class="notice" role="status" aria-live="polite" hidden></p>
<table class="grid"><thead><tr><th>Address</th><th>Chain</th><th>Deployment</th><th>Recorded as</th><th></th></tr></thead>
<tbody>{rows or '<tr><td colspan="5">This machine records no identity of its own: no vault deployment has an active identity, and no local arann has a founding record.</td></tr>'}</tbody></table>"""


def friendly_sheet(act, *, who: Optional[str], local: bool, csrf: str, ui: str) -> str:
    """The sheet of an act that answers questions (`facts`): what it makes, what it costs, whether it can be undone."""
    from . import front
    may = (local and act.local_ok) or (who is not None and who in act.allowed)
    if may:
        gate = ""
    elif act.local_ok:
        gate = ('<div class="notice"><p>To confirm, open this page from your terminal, then reload this sheet:</p>'
                f'{_copy(ui)}</div>')
    elif who:
        gate = f'<p class="notice">{e(act.not_allowed_message or "The identity you signed in with may not confirm this.")}</p>'
    else:
        gate = ('<p class="notice">This needs a sign-in with your wallet. '
                f'<a href="/signin?next=/acts/{e(act.id)}">Sign in with your wallet</a>; you come back to this sheet '
                'afterwards.</p>')
    cmds = "\n".join(shlex.join(["arann", *c[1:]]) for c in [act.command or []])
    said = f'<ul>{"".join(f"<li>{e(x)}</li>" for x in act.lines)}</ul>' if act.lines else ""      # the installer's own words
    hid = f'<input type="hidden" name="csrf" value="{e(csrf)}">'
    return f"""<div class="front sheet-front"><h1>{e(act.title)}</h1>{front.facts(act.facts)}{gate}
<div class="sheet-buttons"><form method="post" action="/acts/{e(act.id)}/confirm" class="inline">{hid}
<button type="submit" class="primary"{"" if may else " disabled"}>Confirm</button></form>
<form method="post" action="/acts/{e(act.id)}/cancel" class="inline">{hid}<button type="submit">Cancel</button></form></div>
<p class="hint">Nothing has been done yet. This sheet closes 10 minutes after it was opened.</p>
<details id="d-sheet"><summary>Details: what this runs</summary><pre class="m">{e(cmds)}</pre>{said}</details></div>"""


def sheet_page(act, *, who: Optional[str], csrf: str, local: bool = False, ui: str = "arann ui") -> str:
    """A confirmation sheet: exactly what will happen, then Confirm or Cancel. Showing it does nothing."""
    if act.facts:
        return friendly_sheet(act, who=who, local=local, csrf=csrf, ui=ui)
    lines = "".join(f"<li>{e(x)}</li>" for x in act.lines)
    cmd = (f'<h2>Command</h2><pre class="m">{e(shlex.join(act.command))}</pre>' if act.command else "")
    needs = ", ".join(f'<span class="m" title="{e(a)}">{e(short(a))}</span>' for a in sorted(act.allowed)) or "nobody here"
    if act.needs_sign_in:
        if local and act.local_ok:
            gate = "<p>Confirming from this computer.</p>"
        elif act.local_ok and who not in act.allowed:
            gate = (f'<div class="notice"><p>To confirm, open this console from your terminal, then reload this sheet, or '
                    f'<a href="/signin?next=/acts/{e(act.id)}">sign in with your wallet</a>:</p><pre class="m">{e(ui)}</pre></div>')
        elif not who:
            gate = (f'<p class="notice">This act needs a sign-in as {needs}. '
                    f'<a href="/signin?next=/acts/{e(act.id)}">Sign in with your wallet</a>; you come back to this '
                    'sheet afterwards.</p>')
        elif who not in act.allowed:
            gate = (f'<p class="notice">Signed in as <span class="m">{e(short(who))}</span>, which this chain '
                    f'does not list as one of its identities here (it needs {needs}). Confirm will be refused.</p>')
        else:
            gate = f'<p>Confirming as <span class="m">{e(who)}</span>.</p>'
    else:
        gate = "<p>This act changes only this machine's own records, so it needs no sign-in.</p>"
    return f"""<h1>{e(act.title)}</h1>
<h2>What will happen</h2><ul class="sheet">{lines}</ul>{cmd}{gate}
<div class="sheet-buttons">
<form method="post" action="/acts/{e(act.id)}/confirm" class="inline"><input type="hidden" name="csrf" value="{e(csrf)}">
<button type="submit">Confirm</button></form>
<form method="post" action="/acts/{e(act.id)}/cancel" class="inline"><input type="hidden" name="csrf" value="{e(csrf)}">
<button type="submit" class="secondary">Cancel</button></form></div>
<p class="foot">Nothing has been done yet. This sheet expires 10 minutes after it was opened.</p>"""


def _job_line(j) -> str:
    if j is None:
        return ""
    verb = {"up": "Starting", "down": "Stopping", "keep-on": "Turning on keep-healthy for",
            "keep-off": "Turning off keep-healthy for", "door-open": "Opening the network door of",
            "door-close": "Closing the network door of", "upgrade-check": "Checking for updates for",
            "upgrade-apply": "Updating", "upgrade-rollback": "Rolling back"}.get(j.verb, j.verb)
    if j.state == "running":
        return f'<p class="notice">{e(verb)} {e(j.deployment)}… (<span class="m">{e(" ".join(j.argv[1:]))}</span>)</p>'
    head = {"done": "done", "turn": "stopped at a step that is yours", "partial": "partly up: some services are waiting"}.get(j.state, f"failed (exit {e(j.exit)})")
    return (f'<details class="notice"{" open" if j.state != "done" else ""}><summary>Last job: '
            f'<span class="m">arann {e(" ".join(j.argv[1:]))}</span>: {head}</summary>'
            f'<pre class="m">{e(j.output or "Its output is on the archive page, under Details.")}</pre></details>')


def services_page(rows: list[dict], *, available: bool, home: str, who: Optional[str], csrf: str,
                  notice: str = "") -> str:
    """Every arann deployment on this machine, its services, and Start / Stop through a sheet."""
    note = f'<p class="notice">{e(notice)}</p>' if notice else ""
    if not available:
        note += ('<p class="notice">arann is not set up on this machine: set <code>MNEM_ARANN</code>, run '
                 '<code>ops/setup.sh</code> so <code>arann/arann</code> works, or put <code>arann</code> on PATH.</p>')
    parts = []
    for r in rows:
        st, dep = r["status"], r["name"]
        busy = bool(r["job"] and r["job"].state == "running")
        if st is None:
            table = f'<p class="notice">{e(r["error"])}</p>'
        else:
            # the local ends of a paused cloud side (the IAP tunnel, the media proxy) are paused, not broken
            far = (st.get("gcp") or {}).get("paused") and {"gcp-tunnel", "gcp-media-proxy"} or set()
            trs = "".join(
                f'<tr><td>{e(s["name"])}</td><td>{badge("paused" if s["name"] in far else "off" if s.get("state") == "off" else "up" if s["running"] and s["healthy"] else ("degraded" if s["running"] else "down"))}</td>'
                f'<td>{e("its far end is paused with the cloud side" if s["name"] in far else s["state"])}</td><td>{e(s["where"])}</td><td class="n">{e(", ".join(map(str, s["ports"])) or "—")}</td>'
                f'<td><a href="/services/{quote(dep)}/{quote(s["name"])}/logs">logs</a></td></tr>' for s in st["services"])
            table = (f'<table class="grid"><thead><tr><th>Service</th><th>Health</th><th>State</th><th>Runs as</th>'
                     f'<th class="n">Ports</th><th></th></tr></thead><tbody>'
                     f'{trs or "<tr><td colspan=6>No services in this deployment.</td></tr>"}</tbody></table>')
            table += gcp_table(st.get("gcp"))
        mode = (st or {}).get("mode")
        ids = r.get("identities") or []
        who_note = ("" if not ids else
                    f'<span class="opt">Start and Stop need a sign-in as {", ".join(e(short(a)) for a in ids)}.</span>')
        if not ids:
            who_note = '<span class="opt">No identity on this machine is recorded for this deployment, so no one can start or stop it here.</span>'
        mode_note = ("" if st is None or mode else
                     '<span class="opt">arann has no record of how these services ran; choose a mode.</span> ')
        sess = ' checked' if mode != "resident" else ""
        res = ' checked' if mode == "resident" else ""
        dis = " disabled" if (busy or not available or st is None) else ""
        acts = (mode_note + f'<form method="post" action="/services/{quote(dep)}/start" class="inline">'
                f'<input type="hidden" name="csrf" value="{e(csrf)}">'
                f'<label><input type="radio" name="mode" value="session"{sess}> for this session</label> '
                f'<label><input type="radio" name="mode" value="resident"{res}> resident (comes back after a restart)</label> '
                f'<button type="submit"{dis}>Start…</button></form>'
                f'<form method="post" action="/services/{quote(dep)}/stop" class="inline">'
                f'<input type="hidden" name="csrf" value="{e(csrf)}"><button type="submit" class="secondary"{dis}>Stop…</button></form>')
        keep = r.get("keep")
        if st is not None and mode == "resident" and keep is not None:
            kv, label = ("keep-off", "Stop keeping healthy…") if keep else ("keep-on", "Keep healthy…")
            acts += (f'<form method="post" action="/services/{quote(dep)}/{kv}" class="inline">'
                     f'<input type="hidden" name="csrf" value="{e(csrf)}"><button type="submit" class="secondary"{dis}>'
                     f'{label}</button></form>')
        door = next((s for s in (st or {}).get("services") or [] if s.get("name") == "door"), None)
        if door is not None:
            dv, dl = (("door-open", "Open to this network…") if door.get("state") == "off" else
                      ("door-close", "Close the door to the network…"))
            acts += (f'<form method="post" action="/services/{quote(dep)}/{dv}" class="inline">'
                     f'<input type="hidden" name="csrf" value="{e(csrf)}"><button type="submit" class="secondary"{dis}>'
                     f'{dl}</button></form>')
        keep_txt = ("" if st is None else
                    " · keep-healthy " + ("on (arann up every 5 min)" if keep else
                                          "off" if keep is False else "unknown (this arann predates F5b)"))
        if st is not None:
            acts += (f'<form method="post" action="/services/{quote(dep)}/delete" class="inline">'
                     f'<input type="hidden" name="csrf" value="{e(csrf)}">'
                     f'<label>type <span class="m">{e(dep)}</span> <input name="confirm" size="12" required '
                     f'autocomplete="off"></label> <button type="submit" class="secondary"{dis}>Delete data…</button></form>')
        overall = badge("up" if st and st["up"] else ("unknown" if st is None else "down"))
        meta = "" if st is None else (f'<span class="opt">running as {e(st["backend"] or "—")} · '
                                      f'genesis <span class="m">{e((st["genesis"] or "—")[:12])}</span> · '
                                      f'{"founded" if st["founded"] else "not founded yet"}{e(keep_txt)}</span>')
        parts.append(f'<h2>{e(dep)} {overall}</h2><p>{meta}</p>{_job_line(r["job"])}{table}'
                     f'<div class="svc-acts">{acts}</div><p>{who_note}</p>')
    body = "".join(parts) or (f'<p>No arann deployment on this machine (none under <code>{e(home)}</code>). '
                              'Run <code>arann begin &lt;name&gt;</code> to make one.</p>')
    return f"""<h1>Services</h1>{note}
<p class="lede">Each archive that runs on this machine, through arann: its chain, object store, Datastore, index,
media server, request processor and watcher. Start and Stop open a sheet that shows the exact command first.</p>
{body}"""


def _feed_table(dep: str, fd: Optional[dict], *, csrf: str, off: bool) -> str:
    """S5: the release feed's per-service table: what each service runs, what the release runs, and Update this
    service / Roll back for the archive's own local services (each through a sheet)."""
    if not fd:
        return ""
    if not fd["services"] and fd.get("error"):
        return f'<p class="opt">Release feed: {e(fd["error"])}</p>'

    def button(verb: str, svc: str, label: str, cls: str = "") -> str:
        return (f'<form method="post" action="/updates/{quote(dep)}/{verb}/{quote(svc)}" class="inline">'
                f'<input type="hidden" name="csrf" value="{e(csrf)}"><button type="submit" class="{e(cls)}"'
                f'{" disabled" if off else ""}>{e(label)}</button></form>')
    trs = []
    for r in fd["services"]:
        acts = ""
        if r["movable"] and fd["ok"] and r["behind"]:
            acts += button("service-update", r["name"], "Update this service…")
        if r["movable"] and r.get("previous"):
            acts += button("service-rollback", r["name"], f"Roll back to {r['previous']}…", "secondary")
        runs = e(r["running"] or "?") + ("" if r["basis"] == "service_install" else ' <span class="opt">(this '
                                         'machine\'s record; not yet confirmed in the book)</span>')
        if r["disagrees"]:
            runs += ' <span class="opt">(the book and this machine disagree)</span>'
        trs.append(f'<tr><td>{e(r["name"])}</td><td>{e(r["where"])}</td><td>{runs}</td>'
                   f'<td>{e(r["target"] or "–")}</td><td>{badge("update" if r["behind"] else "current")}</td>'
                   f'<td>{acts}</td></tr>')
    state = (f'release {e(fd["version"])}, pin verified' if fd["ok"] else
             f'release {e(fd["version"] or "?")} not used: {e(fd.get("error") or fd.get("signature") or "")}')
    return (f'<h3>Per service <span class="opt">(feed {e(fd["url"])}: {state})</span></h3>'
            f'<table class="grid"><thead><tr><th>Service</th><th>Where</th><th>Runs</th><th>Release</th><th></th>'
            f'<th></th></tr></thead><tbody>{"".join(trs)}</tbody></table>')


def updates_page(rows: list[dict], *, available: bool, csrf: str, notice: str = "") -> str:
    """Each deployment's last update check (S6 U6): what would move, from which version to which, the release's
    flags, and Check / Apply / Roll back, each through a sheet that shows the exact command first."""
    note = f'<p class="notice">{e(notice)}</p>' if notice else ""
    if not available:
        note += '<p class="notice">arann is not set up on this machine: run <code>ops/setup.sh</code>.</p>'
    parts = []
    for r in rows:
        dep, uc = r["name"], r.get("check")
        busy = bool(r.get("job") and r["job"].state == "running")
        dis = " disabled" if busy or not available else ""

        def button(verb: str, label: str, cls: str = "", off: bool = False) -> str:
            return (f'<form method="post" action="/updates/{quote(dep)}/{verb}" class="inline">'
                    f'<input type="hidden" name="csrf" value="{e(csrf)}"><button type="submit" class="{e(cls)}"'
                    f'{" disabled" if off else dis}>{e(label)}</button></form>')
        if uc is None:
            parts.append(f'<h2>{e(dep)}</h2>{_job_line(r.get("job"))}<p>No update check yet.</p>'
                         f'<div class="svc-acts">{button("check", "Check for updates…")}</div>')
            continue
        rel = uc.get("release") or {}
        flags = []
        if uc["code_moves"] and rel:
            flags.append("pin verified" if rel["signed"] else f"pin NOT verified ({e(rel['signature'])})")
            if rel["breaking"]:
                flags.append("<b>breaking</b>")
            if rel["chain_write"]:
                flags.append("<b>writes to a chain</b>")
            if rel["migrations"]:
                flags.append("migrations: " + e(", ".join(rel["migrations"])))
            if len(rel["releases"]) > 1:
                flags.append("releases: " + e(", ".join(rel["releases"])))
        head = (f'{e(uc["current"])} → {e(uc["latest"])}' if uc["code_moves"] else
                (f'on {e(uc["current"])}; {len(uc["behind"])} service(s) not yet on it' if uc["behind"] else
                 f'on {e(uc["current"])}, nothing to move'))
        trs = "".join(f'<tr><td>{e(s["name"])}</td><td>{e(s["where"])}</td><td>{e(s["from"] or "?")}</td>'
                      f'<td>{e(s["to"] or "?")}</td><td>{e(s["action"])}</td></tr>' for s in uc["services"])
        table = (f'<table class="grid"><thead><tr><th>Service</th><th>Where</th><th>Runs</th><th>After</th>'
                 f'<th>What the update does</th></tr></thead><tbody>'
                 f'{trs or "<tr><td colspan=5>installed.json records no service yet.</td></tr>"}</tbody></table>')
        la = uc.get("last_auto")
        meta = (f'<span class="opt">checked {e(uc["checked_at"])}'
                + (f' · could not fetch: {e(uc["fetch_error"])}' if uc["fetch_error"] else "")
                + (f' · the check failed: {e(uc["error"])}' if uc.get("error") else "")
                + f' · auto-update {e(uc["auto"])}'
                + (f' · last auto-update {e(la["outcome"])} ({e(la["to"])}){": " + e(la["error"]) if la["error"] else ""}'
                   if la else "") + '</span>')
        table += _feed_table(dep, uc.get("feed"), csrf=csrf, off=bool(dis))
        unverified = uc["code_moves"] and not rel.get("signed")
        acts = button("check", "Check again…", "secondary")
        if uc["available"]:
            acts = button("apply", "Update all…", off=unverified or not rel) + acts
        if r.get("google"):                  # there is no going back for all of them at once there
            acts += f'<a class="button secondary" href="/d/{quote(dep)}">Open {e(dep)}</a>'
        else:
            acts += button("rollback", "Roll back the last update…", "secondary")
        why = ('<p class="opt">The release pin is not verified, so it is not applied from here. Check where it came '
               f'from; to apply it anyway, run <code>arann upgrade {e(dep)} --apply --yes --allow-unverified</code> '
               'in your own terminal.</p>' if uc["available"] and unverified else "")
        if r.get("google"):
            why += (f'<p class="opt">This archive runs on Google Cloud. An update stops at the first service that fails, and what '
                    f'already moved stays. Each service can go back by itself, on <a href="/d/{quote(dep)}">its page</a>.</p>')
        notes = "".join(f'<li>{e(n)}</li>' for n in uc["notes"])
        cu = uc.get("chain_upgrade")
        if cu:                                # its own item: no button here moves a chain
            notes += (f'<li><b>Chain upgrade available</b>: Metarium <span class="m">{e(cu["from"][:12])}</span> → '
                      f'<span class="m">{e(cu["to"][:12])}</span> (release {e(cu["release"])}). {e(cu["note"])}</li>')
        parts.append(f'<h2>{e(dep)} {badge("update" if uc["available"] else "current")}</h2><p>{head}'
                     f'{" · " + " · ".join(flags) if flags else ""}</p><p>{meta}</p>{_job_line(r.get("job"))}{table}'
                     f'{"<ul>" + notes + "</ul>" if notes else ""}{why}<div class="svc-acts">{acts}</div>')
    body = "".join(parts) or "<p>No arann deployment on this machine.</p>"
    return f"""<h1>Updates</h1>{note}
<p class="lede">What a new Archivist release would move on each archive here, service by service. Nothing is applied
until you confirm it on a sheet; each service gets its check before it takes traffic. On an archive that runs on this
computer, what moved is put back if one fails. <code>arann keep</code> checks once a day.</p>
{body}"""


def logs_page(dep: str, svc: str, text: str) -> str:
    return (f'<p class="crumb"><a href="/services">Services</a> › {e(dep)} › {e(svc)}</p>'
            f'<h1>{e(svc)} logs</h1><p class="lede">The last lines of <span class="m">{e(svc)}</span>\'s log, as '
            f'<span class="m">arann logs {e(dep)} {e(svc)}</span> prints them.</p>'
            f'<pre class="m log">{e(text) or "(empty)"}</pre>')


# ── the chain's nodes and validators (hybrid H4, docs/hybrid-mode-plan.md §4) ─────────────────────────

def finality_needed(n: int) -> int:
    """GRANDPA's rule, as arann's chain.finality_needed states it: n - floor((n-1)/3) validators online."""
    return n - (n - 1) // 3


def finality_table(now: Optional[int], after: Optional[int]) -> str:
    """The rows 1 to 7 (and the set itself when larger), marking where the chain is and where this change leaves it."""
    sizes = sorted(set(range(1, 8)) | {x for x in (now, after) if x})
    rows = []
    for n in sizes:
        need = finality_needed(n)
        mark = " ← after this" if n == after else (" ← now" if n == now else "")
        rows.append(f'<tr><td class="n">{n}</td><td class="n">{need}</td><td class="n">{n - need}</td>'
                    f'<td>{e(mark)}</td></tr>')
    return ('<table class="grid"><thead><tr><th class="n">Validators</th><th class="n">Online needed</th>'
            f'<th class="n">Can be away</th><th></th></tr></thead><tbody>{"".join(rows)}</tbody></table>')


def _fragile(n: int) -> Optional[str]:
    """The warning for a set whose finality waits on EVERY validator while it has more than one (2 and 3), as arann's
    chain.finality_warning words it."""
    if n == 2:
        return ("2 validators: finality stops whenever either is offline (this laptop sleeping counts). Blocks keep "
                "coming, but nothing new is final until both are back.")
    if n == 3:
        return ("3 validators: finality needs all 3 online, so it is less available than one validator. Use 1 "
                "(always-on) or 4 (one can be away).")
    return None


CHAIN_OPTIONS = (("add-here", "Add a node here"), ("add-cloud", "Add a node on my cloud"),
                 ("promote", "Promote to validator"), ("demote", "Demote"), ("remove", "Remove"))


def chain_cards(dep: str) -> list[tuple[str, str]]:
    """Prompt cards: text to copy into a Claude session in the Archivist environment. Claude does the work with the
    same commands, each act on the person's word."""
    return [
        ("Add a validator on my cloud",
         f"Add a validator on my Google Cloud for the archive {dep}. Check `arann chain nodes {dep}` first, show me "
         f"the finality table for the set it will make, then plan `arann render {dep} --role validator` and tell me "
         f"what each item costs. Tell me plainly that arann does not yet link this machine's node to the VM, so the "
         f"VM cannot sync and must not be promoted until that exists. Ask for my yes before every item of `arann "
         f"apply`, and for my recovery words only at the hidden prompt in my own terminal."),
        ("Make this laptop a plain node",
         f"I want this laptop to be a plain node of {dep}, not a validator, so it can sleep without stopping "
         f"finality. Read `arann chain nodes {dep}`, check that another validator keeps finality going without this "
         f"one, and walk me through `arann chain demote {dep}`, which I sign in my own terminal."),
        ("Why isn't my chain finalizing?",
         f"My archive {dep} is not finalizing. Run `arann chain nodes {dep} --json`, compare the finalized block "
         f"with the best, say how many validators must be online (n - floor((n-1)/3)) and which of mine are not, "
         f"and tell me the fix. Change nothing without my word."),
        ("Add a third validator",
         f"I am thinking of adding a third validator to {dep}. Read `arann chain nodes {dep}` and answer from the "
         f"finality table: three validators need all three online, which is less available than one. Offer four (one "
         f"can be away) or staying at one, and change nothing."),
    ]


def chain_section(dep: str, c: Optional[dict], *, error: Optional[str] = None) -> str:
    """One archive's chain, on its card: every node, the finality line (highlighted when the set is fragile or
    finality is stalled), the options (each a sheet that runs nothing) and the prompt cards."""
    if error or not c:
        return (f'<h3>Chain</h3><p class="opt">The chain\'s nodes are not read now: {e(error or "no answer")}. '
                f'<code>arann chain nodes {e(dep)}</code> says more.</p>')
    rows = []
    for n in c["nodes"]:
        tag = "validator" if n["role"] == "validator" else ("node" if n["role"] == "node" else "node?")
        here = " ← answering here" if n["answering"] else ""
        fin = "—" if n["finalized"] is None else num(n["finalized"])
        rows.append(f'<tr><td>{e(n["where"])}</td><td>{e(tag)}</td><td class="n">{num(n["best"])}</td>'
                    f'<td class="n">{fin}</td><td>{e(n["health"])}{e(here)}</td></tr>')
    nodes = ('<table class="grid"><thead><tr><th>Where</th><th>Role</th><th class="n">Best</th>'
             '<th class="n">Finalized</th><th>Health</th></tr></thead><tbody>'
             f'{"".join(rows) or "<tr><td colspan=5>No node seen.</td></tr>"}</tbody></table>')
    f = c.get("finality")
    if c.get("validators") is None or not f:
        line = '<p class="opt">The validator set could not be read, so what finality needs is not known.</p>'
    else:
        st = f["state"]
        line = f'<p class="card-why"><b>{e(f["line"][:1].upper() + f["line"][1:])}</b>'
        line += (" · finalizing" if st == "ok" else (" · syncing" if st == "syncing" else ""))
        line += "</p>"
        if st == "stalled":
            line += (f'<p class="notice"><b>Finality is stalled</b>: the finalized block is '
                     f'{(c["best"] or 0) - (c["finalized"] or 0)} behind the best. At least {f["needed"]} of '
                     f'{f["validators"]} validators must be online; check their machines.</p>')
        warn = _fragile(f["validators"])
        if warn:
            line += f'<p class="notice"><b>Fragile:</b> {e(warn)}</p>'
    opts = " ".join(f'<a class="button" href="/chain/{quote(dep)}/{v}">{e(t)}…</a>' for v, t in CHAIN_OPTIONS)
    cards = "".join(
        f'<details><summary>{e(t)}</summary><p class="opt">Copy this into a Claude session in the Archivist '
        f'environment:</p>{_copy(text)}</details>' for t, text in chain_cards(dep))
    return (f'<h3>Chain <span class="opt">{e(c["chain"])}, best {num(c["best"])}, finalized {num(c["finalized"])}'
            f'</span></h3>{line}{nodes}<p class="card-acts">{opts}</p><h4>Ask Claude</h4>{cards}')


def chain_sheet_page(dep: str, verb: str, c: Optional[dict], *, node: Optional[int] = None) -> str:
    """The sheet behind a chain option: what will happen, who signs, the cost, and the exact commands to run in the
    person's own terminal. It runs nothing and never takes the words: every chain write is signed there."""
    title = dict(CHAIN_OPTIONS)[verb]
    n_now = len(c["validators"]) if c and c.get("validators") else None
    nn = node if node else 2
    d = quote(dep)
    back = f'<p class="crumb"><a href="/overview">Overview</a> › {e(dep)} › {e(title)}</p>'
    who = ("<b>You sign it</b>, in your own terminal: it asks for your recovery words at a hidden prompt, checks "
           "them against the chain's sudo, signs in memory and forgets them. This page never sees them.")
    if verb == "add-here":
        what = ("A node of this chain on this machine: it follows the chain and keeps a full copy, and holds no keys, so "
                "this laptop can sleep or travel without stopping finality (when a validator runs elsewhere).")
        cmds = [f"arann node join {dep} --spec <the chain's raw chainspec .json> --rpc <their RPC> --bootnode "
                f"<their p2p address> --full"]
        cost, sign = "Nothing on Google Cloud; disk on this machine.", "Nothing is signed: it adds no validator."
        after = None
    elif verb == "add-cloud":
        what = ("A GCE VM in your own Google Cloud project, joined to this chain: a validator (its two session seeds go "
                "only to that VM's Secret Manager, made on this machine from your words) or a plain archive node (no "
                "keys). The VM has no public address; only Google's IAP reaches it.")
        cmds = [f"arann apply {dep} --role validator --node {nn}", f"arann apply {dep} --role node --node {nn}",
                f"arann chain promote {dep} --node {nn} --check"]
        cost = (f"An estimate, not read from your settings: about US$74 a month at list price for arann's defaults "
                f"(one e2-standard-2 and a 100 GB disk). `arann render {dep} --role validator` shows the exact figure "
                f"for your project, and apply runs each item only on your yes.")
        sign = ("Every item of apply is your yes. A validator VM does NOT author until you promote it, which is a signed "
                "chain write. NOT BUILT YET: arann does not link this machine's node to the VM, so a new VM has no "
                "peers, cannot sync, and must not be promoted until that link exists.")
        after = None
    elif verb == "promote":
        what = (f"Make a synced node a validator: fund it, set its session keys and add it to the set, in one batch. It "
                f"refuses a node that is not synced, one already in the set, and a chain whose finality is stalled.")
        cmds = [f"arann chain promote {dep} --node {nn} --check", f"arann chain promote {dep} --node {nn}"]
        cost, sign, after = "No Google Cloud cost of its own (the node already runs).", who, (n_now + 1 if n_now else None)
    elif verb == "demote":
        what = ("Take a validator out of the set (`removeValidator`). It refuses to remove the last validator, and a "
                "demote that would leave finality waiting on a node that is not online.")
        cmds = [f"arann chain demote {dep} --node {nn} --check", f"arann chain demote {dep} --node {nn}"]
        cost, sign, after = "No cost; the node keeps running as a plain node.", who, (n_now - 1 if n_now and n_now > 1 else None)
    else:   # remove
        what = ("Remove a node you added. Demote it first if it is a validator (above). arann does not delete a VM yet "
                "(retiring the cloud side is a later step): a cloud node is deleted by hand in the Google Cloud "
                "console, its disk and its keystore secret with it.")
        cmds = [f"arann chain demote {dep} --node {nn}   # only if it is a validator",
                f"arann chain nodes {dep}   # to see what is left"]
        cost = "A VM and its disk bill until you delete them in Google Cloud."
        sign, after = who + " (the demote only; deleting a VM is your own act in Google Cloud.)", None
    table = ""
    if verb in ("promote", "demote", "add-cloud") and n_now:
        table = (f'<h3>What finality needs</h3>{finality_table(n_now, after)}')
        warn = _fragile(after) if after else None
        if warn:
            table += f'<p class="notice"><b>Fragile after this:</b> {e(warn)}</p>'
    elif verb in ("promote", "demote"):
        table = '<p class="opt">The validator set could not be read now, so the finality table is not shown.</p>'
    cmd_html = "".join(_copy(x) for x in cmds)
    return (f'{back}<h1>{e(title)}</h1><p class="lede">{e(what)}</p>'
            f'<table class="kv"><tr><th>Who signs</th><td>{sign}</td></tr>'
            f'<tr><th>Cost</th><td>{e(cost)}</td></tr></table>{table}'
            f'<h3>Run in your own terminal</h3>{cmd_html}'
            f'<p class="foot">This sheet runs nothing. Node number {nn} is a guess: it is the number the validator\'s '
            f'keys were made for (`--node N`); change it in the address (<code>?node=N</code>) to see the commands for '
            f'another.</p>')


def gcp_table(g: Optional[dict]) -> str:
    """A deployment's parts on Google Cloud, each linked into Google's console (links checked in services.py)."""
    if not g:
        return ""
    if g.get("error"):
        return f'<p class="notice">On Google Cloud: {e(g["error"])}</p>'
    if not g.get("parts"):
        return ""
    rows_ = []
    for p in g["parts"]:
        where_ = (f'<a href="{e(p["address"])}">{e(p["address"])}</a>' if p["address"] else e(p["resource"]))
        link = (f'<a href="{e(p["console_url"])}" target="_blank" rel="noopener">open in Google Cloud ↗</a>'
                if p["console_url"] else "")
        rows_.append(f'<tr><td>{e(p["part"])}</td><td>{e(p["kind"])}</td><td>{where_}</td><td>{link}</td></tr>')
    trs = "".join(rows_)
    bill = (f' · <a href="{e(g["billing_url"])}" target="_blank" rel="noopener">billing ↗</a>' if g.get("billing_url") else "")
    return (f'<h3>On Google Cloud <span class="opt">project {e(g.get("project"))}, {e(g.get("region"))}{bill}</span></h3>'
            f'<table class="grid"><thead><tr><th>Part</th><th>What</th><th>Where</th><th></th></tr></thead>'
            f'<tbody>{trs}</tbody></table>')


def gcp_pause_button(dep: str, g: dict, *, csrf: str, busy: bool) -> str:
    """The archive's Pause / Resume, in its card's header: one prominent button that opens the signed sheet (arann's
    plan, word for word). Nothing runs without the sheet's Confirm."""
    if not csrf or not g.get("parts") or g.get("error"):
        return ""
    paused = g.get("paused")
    dis = " disabled" if busy else ""

    def form(verb: str, label: str, cls: str) -> str:
        return (f'<form method="post" action="/services/{quote(dep)}/{verb}" class="inline card-act">'
                f'<input type="hidden" name="csrf" value="{e(csrf)}">'
                f'<button type="submit" class="{cls}"{dis}>{label}</button></form>')
    if paused and g.get("drift"):        # partly paused: restore the rest, or stop again what runs
        return (f'<div class="card-acts">{form("gcp-start", "Resume the archive…", "primary big")}'
                f'{form("gcp-pause", "Pause again…", "big")}</div>')
    if paused:
        return form("gcp-start", "Resume the archive…", "primary big")
    return form("gcp-pause", "Pause the archive…", "primary big")


_DRIFT_WORDS = {"chain": "the chain's node VM is running", "index": "App Engine is serving the index"}


def gcp_pause_line(g: dict) -> str:
    """What the button does, and the month it saves or costs (the last plan's estimate, when there is one). The
    running month is a floor: App Engine, Cloud Run and Datastore bill by use and are not in it."""
    if not g.get("parts") or g.get("error"):
        return ""
    est, paused = g.get("estimate"), g.get("paused")
    usd = lambda v: f"US${v:,.2f}"  # noqa: E731
    some = " (some prices could not be read)" if est and est.get("partial") else ""
    if paused:
        state = str(paused.get("state") or "")
        if state == "unreadable":
            return ('<p class="card-why"><b>The pause record could not be read</b>, so this page cannot say whether '
                    'the cloud side is paused. <b>Resume</b> opens a sheet that reads it again.</p>')
        if state == "paused" and g.get("drift"):
            live = "; ".join([_DRIFT_WORDS[p] for p in g["drift"] if p in _DRIFT_WORDS] + list(g.get("drift_what") or []))
            return (f'<p class="card-why"><b>Partly paused</b>: {e(live)}, although arann paused the cloud side '
                    f'since {e(paused.get("since") or "?")} and the rest is still stopped. It bills as running'
                    f'{e(", not about " + usd(est["paused_usd"]) + " a month") if est else ""}. <b>Resume</b> '
                    f'restores the rest; <b>Pause again</b> stops what is running.</p>')
        if state != "paused":
            return (f'<p class="card-why"><b>{e(state.capitalize() or "Unfinished")}</b> since '
                    f'{e(paused.get("since") or "?")}: the pause did not finish, so some of the cloud side may still '
                    f'run. <b>Resume</b> opens a sheet that shows what is stopped and brings it back.</p>')
        cost = f"; at least {usd(est['running_usd'])} a month once running{some}" if est else ""
        unread = (f' <b>Not checked against the project</b> ({e(g["drift_unread"])}): it may differ from the record.'
                  if g.get("drift_unread") else "")
        return (f'<p class="card-why"><b>Paused</b> since {e(paused.get("since") or "?")}: the chain, the index and '
                f'the console are stopped; disks, buckets and Datastore are kept'
                f'{e(" (about " + usd(est["paused_usd"]) + " a month while paused)") if est else ""}. '
                f'<b>Resume</b> starts them again (a few minutes){e(cost)}.{unread}</p>')
    cost = (f"; about {usd(est['paused_usd'])} a month while paused, instead of at least "
            f"{usd(est['running_usd'])} running{some}" if est else "; the sheet shows what it saves")
    return (f'<p class="card-why"><b>Pause</b> stops the chain, the index and the console, and keeps disks, buckets '
            f'and Datastore{e(cost)}.</p>')


def mask_email(email: str) -> str:
    """m***@example.org: the Overview is served without a sign-in, so it never prints a whole owner email."""
    name, _, host = email.partition("@")
    return f"{name[:1]}***@{host}"


def cloud_console_login_card(dep: str) -> str:
    """The logins of a console on the person's own Google Cloud project (docs/cloud-console-owner-design.md): what the
    guided `arann cloud-console` step does, in the same plain words it prints, and the one line that starts it. The step
    runs in the person's own terminal because it asks for their password there and shows the authenticator key once."""
    d = e(dep)
    cmd = lambda a: f'<code>arann cloud-console {a} {d} --email you@example.org</code>'  # noqa: E731
    return (
        '<div class="console-card"><h3>Console login</h3>'
        '<p class="opt">Nobody can sign up to this console; you make the logins here. The guided step shows this sheet '
        'again, asks for your yes, and does the rest (it finds or fetches a Python itself).</p>'
        '<ul class="sheet">'
        '<li><b>What it does:</b> makes one login for this archive\'s custodian console, or resets its password or authenticator.</li>'
        '<li><b>Access it uses:</b> your own Google login on this computer. It writes one account record in this '
        'archive\'s project and reads the password pepper. Nothing else.</li>'
        '<li><b>What the login can do:</b> sign in, and act through custodian-session, which can sign on the chain for this archive.</li>'
        '<li><b>Isolation:</b> every archive has its own Google project, accounts, secrets and database.</li>'
        '<li><b>Risks:</b> your password and authenticator are the keys; recovery codes are shown once; the Google login '
        'file lets programs on this computer use your cloud access until revoked (the step offers to revoke it at the end).</li></ul>'
        f'<p>In your terminal: first owner {cmd("create-owner")}<br>forgot the password {cmd("reset-password")}'
        f'<br>lost the phone {cmd("reset-2fa")}</p></div>')


def local_console_card(dep: str, info: Optional[dict], *, csrf: str = "") -> str:
    """The Overview's card for the custodian console that runs on this machine (S4d, plan §2.6): its state, the way
    in, its owners and "Show my console password". `info` is {"card": arann's view, "state": ...}."""
    card = (info or {}).get("card")
    state = (info or {}).get("state") or "unknown"
    custodians = (info or {}).get("custodians") or []
    head = f'<div class="console-card"><h3>Custodian console on this machine {badge(state.replace(" ", "-"))}</h3>'
    if card is None:
        return head + ('<p class="opt">arann did not say whether a console is installed (it did not answer, or it is '
                       'from before S4). Reload in a few seconds; if it stays, update arann.</p></div>')
    if not card["installed"]:
        return head + (f'<p class="opt">Not installed. In your terminal: <code>arann adopt {e(dep)} console '
                       f'&lt;mnem-cloud checkout&gt;</code>, then <code>arann console {e(dep)} install --owner '
                       f'you@example.org</code>, then <code>arann up {e(dep)}</code>.</p></div>')
    lines = [f'<p class="opt">Build <span class="m">{e(card["commit"][:12])}</span>.</p>']
    if card.get("stale"):
        lines.append(f'<p class="notice">{e(card["stale"].replace("<dep>", dep))}</p>')
    if state == "up" and card.get("url"):
        lines.append(f'<p><a class="button" href="{e(card["url"])}" target="_blank" rel="noopener">'
                     f'Open the custodian console ↗</a> <span class="m">{e(card["url"])}</span></p>')
    elif state == "up":
        lines.append('<p class="opt">It is running; its port is not recorded (<code>arann init '
                     f'{e(dep)} --refresh</code>).</p>')
    elif state == "unknown":
        lines.append('<p class="opt">arann does not list the console\'s services yet: '
                     f'<code>arann init {e(dep)} --refresh</code>.</p>')
    else:
        lines.append(f'<p class="opt">It is not answering. Start the archive: <a href="/services">services →</a> '
                     f'or <code>arann up {e(dep)}</code>.</p>')
    if card["owners"]:
        owners = "".join(
            f'<li><span class="m">owner {i}: {e(mask_email(o))}</span> '
            + (f'<form method="post" action="/console/{e(dep)}/password" class="inline custodian-only" hidden '
               f'data-custodian="{e(" ".join(custodians))}">'
               f'<input type="hidden" name="csrf" value="{e(csrf)}"><input type="hidden" name="owner" value="{i}">'
               '<button type="submit" class="secondary">Show my console password</button></form>'
               if card["can_reset"] and custodians else "") + "</li>" for i, o in enumerate(card["owners"], 1))
        lines.append(f'<p><b>Owners:</b></p><ul class="sheet">{owners}</ul>')
    if not card["can_reset"]:
        lines.append(f'<p class="opt">{e(card["why_no_reset"])}</p>')
    elif not custodians:
        lines.append('<p class="opt">This machine records no custodian identity for this archive, so no password can '
                     'be shown from here.</p>')
    else:
        lines.append('<p class="opt">Only the archive\'s custodian identity ('
                     + ", ".join(f'<span class="m">{e(short(a))}</span>' for a in custodians)
                     + ') sees the button, once signed in with its wallet.</p>')
        lines.append('<p class="opt">A password cannot be read back, so this makes a new one-time password and shows it '
                     'once, after you sign in with your wallet and confirm. To put one on the clipboard without '
                     f'showing it, run <code>arann console {e(dep)} user reset-password &lt;email&gt; --to-clipboard</code> '
                     'yourself.</p>')
    return head + "".join(lines) + "</div>"


def secret_page(title: str, secret: str, *, back: str = "/overview") -> str:
    """A secret, shown once. Only the response to a Confirm carries it: no redirect, no URL, not cacheable."""
    return f"""<h1>{e(title)}</h1>
<p class="notice"><b>This is the only time it is shown.</b> Copy it into your password manager now. Reloading or
leaving this page loses it; if you do, make another from the Overview.</p>
<pre class="m secret" id="one-time-secret">{e(secret)}</pre>
<p>The old password no longer works. Sign in with this one and your authenticator's six digits, then change it from
the console's account page.</p>
<p><a class="button" href="{e(back)}">Done: back to the Overview</a></p>"""


def home_page(rows: list[dict], *, available: bool, consoles: dict, csrf: str = "", notice: str = "") -> str:
    """The Archivist's minimal home: each archive on this machine, what runs where, and the way to its custodian
    console. `consoles` maps a deployment to a custodian-console URL that ANSWERED (never an unchecked guess).
    With `csrf`, a placed archive's cloud side has Pause / Start (each through a sheet)."""
    new = ('<div class="card"><h3>Make a new archive</h3><p>Ask your AI agent to use the Archivist\'s '
           '<code>mnem-selfhost</code> skill, or run <code>arann/arann begin &lt;name&gt;</code> in your own terminal. '
           'Your recovery words are shown once, in your terminal, for you to write down; this page never sees them.</p></div>')
    later = ('<div class="card soon"><h3>Bring another archive under management <span class="pr">later</span></h3>'
             '<p>Run a node or a validator for someone else\'s archive, on their invitation. Not built yet.</p></div>')
    if not available:
        return ('<h1>Archivist</h1><p class="notice">arann is not set up on this machine: run <code>ops/setup.sh</code>.</p>' + new)
    if not rows:
        return ('<h1>Archivist</h1><p class="lede">There is no archive on this machine yet.</p>' + new + later)
    note = f'<p class="notice">{e(notice)}</p>' if notice else ""
    cards = []
    for r in rows:
        dep, st = r["name"], r.get("status")
        if st is None:
            cards.append(f'<div class="card"><h2>{e(dep)}</h2><p class="notice">{e(r.get("error"))}</p></div>')
            continue
        local = [x for x in st["services"] if x.get("state") != "off"]
        g = st.get("gcp") or {}
        placed = bool(g.get("parts"))
        # nothing running here is fine when everything is on GCP (review of #1239)
        ok = all(x["running"] and x["healthy"] for x in local) if local else placed
        console = consoles.get(dep)
        go = (f'<p><a class="button" href="{e(console)}" target="_blank" rel="noopener">Open the custodian console ↗</a></p>'
              + cloud_console_login_card(dep) if console else
              ('<p class="opt">The custodian console is paused with the cloud side: App Engine is switched off on '
               'purpose, and Start brings it back.</p>' if g.get("paused") else
              ('<p class="opt">No custodian console answers for this archive yet: the <code>mnem-selfhost</code> skill '
               'deploys it into the same Google Cloud project (mnem cloud <code>ops/selfhost/deploy.py</code>).</p>'
               if placed else
               (local_console_card(dep, r["console"], csrf=csrf) if r.get("console") else
                '<p class="opt">An archive on this machine has no custodian console yet (local mode is coming).</p>'))))
        here = ", ".join(e(x["name"]) for x in local) or "nothing"
        job = r.get("job")
        busy = bool(job and job.state == "running")
        cards.append(
            f'<div class="card"><div class="card-head"><h2>{e(dep)} '
            f'{_card_badge(g, ok)}</h2>'
            f'{gcp_pause_button(dep, g, csrf=csrf, busy=busy)}</div>{gcp_pause_line(g)}'
            f'<p class="lede">{"Placed on Google Cloud, with part of it on this machine." if placed else ("Where it runs could not be read." if g.get("error") else "Runs on this machine.")}'
            f' <a href="/services">services →</a></p>{go}'
            f'<p><b>On this machine:</b> {here}.</p>{gcp_table(g)}'
            f'{chain_section(dep, r["chain"], error=r.get("chain_error")) if "chain" in r else ""}{_job_line(job)}'
            '</div>')
    return '<h1>Your archives</h1>' + note + "".join(cards) + new + later
