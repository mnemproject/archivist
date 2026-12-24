"""kilai's `index.html` (kilai build plan K4) — a PURE renderer: a `/kilai` subtree in, one static page out.

kilai is an app; installing it on a chain is the namespace `/kilai`. Its own namespace book holds this page,
which shows the spaces under it (`/kilai/mnemproject`, `/kilai/security`, …) and, in each, the repos: the
projectless code books `create_book(name=)` named (K1), each with its `mnem::<chain>/<path>/<name>` remote (K3's
name form), a copy-ready `git clone` line, the head branch and short sha, and its tags.

The input is a plain dict, so the tool that reads the ledger and the books (custodian-toolbox
`render_kilai_index`) and any test can build it alike:

    {"path": "/kilai", "display": "kilai" | None, "note": None,
     "repos": [<repo>, ...],                                  # books directly under the root namespace
     "namespaces": [{"name": "mnemproject", "path": "/kilai/mnemproject", "display": None,
                     "note": None, "repos": [<repo>, ...]}, ...]}

    <repo> = {"name", "channel_id", "book_uuid", "head": {"branch", "sha"} | None, "tags": [...], "note": None,
              "address": "name" | "channel"}

`address: "channel"` (set by the reader when the name does not resolve under K3's rule: ambiguous, or not an
active repo) shows the channel form `mnem::<chain>/ch<N>` instead of the name form.

UNTRUSTED INPUT. Names, displays, tags and notes come from books other people write. EVERY string taken from
`tree` is HTML-escaped (`_e`), attribute values included; nothing from a record is ever placed in a URL, a
script or a style. The page has no script at all and loads nothing: inline CSS, system fonts, light and dark
through `prefers-color-scheme`.

DETERMINISTIC. The same `tree` gives the same bytes apart from `generated_at`: namespaces sort by path, repos
by (name, channel), tags by name. `generated_at` sits in exactly one `<meta>` and one `<time>`, and
`generated_at_of` reads it back, so a writer can re-render with the page's own stamp and compare bytes.
"""
from __future__ import annotations

import html
import re
from typing import Any, Iterable, Optional

SHORT_SHA = 12
_GENERATED_META = re.compile(r'<meta name="kilai-generated-at" content="([^"]*)">')

_CSS = """
:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a64;--line:#e4e1d8;--card:#ffffff;--accent:#2f5d50;--code:#f2f0ea;
--chip:#ece9e0;--warn:#8a4b12}
@media (prefers-color-scheme: dark){:root{--bg:#141413;--fg:#ecebe6;--muted:#9c9a92;--line:#2c2b28;
--card:#1c1b19;--accent:#8fc1b0;--code:#232220;--chip:#2a2926;--warn:#e0a46a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
main{max-width:920px;margin:0 auto;padding:32px 16px 48px}
header{border-bottom:1px solid var(--line);padding-bottom:16px;margin-bottom:24px}
h1{font-size:26px;margin:0 0 4px;letter-spacing:-.01em}
h2{font-size:18px;margin:0 0 2px}
.sub,.path,.meta{color:var(--muted);font-size:13px}
code,pre,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px}
section.space{margin:0 0 28px}
section.space>header{border:0;padding:0;margin:0 0 10px}
ul.repos{list-style:none;margin:0;padding:0;display:grid;gap:10px}
li.repo{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px;min-width:0}
.repo h3{font-size:16px;margin:0 0 6px}
.remote{color:var(--accent);word-break:break-all}
pre.clone{margin:8px 0;padding:8px 10px;background:var(--code);border-radius:6px;overflow-x:auto;
user-select:all;-webkit-user-select:all;white-space:pre}
.head{margin:4px 0}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 0;padding:0;list-style:none}
.tags li{background:var(--chip);border-radius:999px;padding:1px 9px}
.note{color:var(--warn);font-size:13px;margin:4px 0 0}
.empty{color:var(--muted);font-style:italic}
footer{border-top:1px solid var(--line);margin-top:32px;padding-top:12px}
""".strip()


def _e(value: Any) -> str:
    """HTML-escape anything that came from a record — text and attribute values alike (quotes included)."""
    return html.escape("" if value is None else str(value), quote=True)


def remote_of(chain: str, path: str, name: str) -> str:
    """The repo's git remote in K3's name form: `mnem::<chain>/<namespace path, no leading slash>/<name>`."""
    return f"mnem::{chain}/{str(path).strip('/')}/{name}"


def channel_of(value: Any) -> Optional[int]:
    """A positive channel number, or None — only a real int ever reaches a channel-form remote."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def generated_at_of(page: Any) -> Optional[str]:
    """The `generated_at` a page was rendered with (unescaped), or None when it is not one of these pages."""
    if isinstance(page, (bytes, bytearray)):
        page = bytes(page).decode("utf-8", errors="replace")
    m = _GENERATED_META.search(page or "")
    return html.unescape(m.group(1)) if m else None


def _sorted_repos(repos: Iterable[dict]) -> list:
    return sorted((r for r in repos or () if isinstance(r, dict)),
                  key=lambda r: (str(r.get("name") or ""), str(r.get("channel_id") or "")))


def _repo(r: dict, *, chain: str, ns_path: str) -> str:
    name = str(r.get("name") or "")
    if r.get("address") == "channel":            # the name does not resolve (K3's rule): the channel form, or none
        ch = channel_of(r.get("channel_id"))
        remote = f"mnem::{chain}/ch{ch}" if ch is not None else None
    else:
        remote = remote_of(chain, ns_path, name)
    out = ['<li class="repo">', f'<h3>{_e(name)}</h3>']
    if remote is None:
        out.append('<div class="empty">no remote address</div>')
    else:
        out += [f'<div class="mono remote">{_e(remote)}</div>',
                f'<pre class="clone"><code>git clone {_e(remote)}</code></pre>']
    head = r.get("head") if isinstance(r.get("head"), dict) else None
    if head and head.get("sha"):
        sha = str(head.get("sha"))
        out.append(f'<div class="head">head <span class="mono">{_e(head.get("branch") or "?")}</span> at '
                   f'<span class="mono" title="{_e(sha)}">{_e(sha[:SHORT_SHA])}</span></div>')
    else:
        out.append('<div class="head empty">no head</div>')
    tags = sorted({str(t) for t in (r.get("tags") or ()) if t is not None})
    if tags:
        out.append('<ul class="tags mono" aria-label="tags">' + "".join(f"<li>{_e(t)}</li>" for t in tags) + "</ul>")
    meta = [f"ch{_e(r.get('channel_id'))}"] if r.get("channel_id") is not None else []
    if r.get("book_uuid"):
        meta.append(f'book <span class="mono">{_e(r.get("book_uuid"))}</span>')
    if meta:
        out.append(f'<div class="meta">{" · ".join(meta)}</div>')
    if r.get("note"):
        out.append(f'<p class="note">{_e(r.get("note"))}</p>')
    out.append("</li>")
    return "".join(out)


def _space(ns: dict, *, chain: str, title: Optional[str] = None) -> str:
    path = str(ns.get("path") or "")
    heading = title if title is not None else (ns.get("display") or ns.get("name") or path)
    repos = _sorted_repos(ns.get("repos"))
    out = [f'<section class="space" id="{_e("ns:" + path)}">',
           f'<header><h2>{_e(heading)}</h2><div class="path mono">{_e(path)}</div></header>']
    if ns.get("note"):
        out.append(f'<p class="note">{_e(ns.get("note"))}</p>')
    if repos:
        out.append('<ul class="repos">' + "".join(_repo(r, chain=chain, ns_path=path) for r in repos) + "</ul>")
    elif not ns.get("sealed"):                        # nobody looked in a sealed one: nothing is said of it
        out.append('<p class="empty">No repos here yet.</p>')
    out.append("</section>")
    return "".join(out)


def render_index(tree: dict, *, chain: str, generated_at: str) -> str:
    """The static, self-contained `index.html` for `tree` on `chain` (see the module docstring)."""
    tree = tree if isinstance(tree, dict) else {}
    root = str(tree.get("path") or "/kilai")
    title = tree.get("display") or root
    spaces = sorted((n for n in tree.get("namespaces") or () if isinstance(n, dict)),
                    key=lambda n: str(n.get("path") or ""))
    body = []
    if tree.get("note"):
        body.append(f'<p class="note">{_e(tree.get("note"))}</p>')
    if _sorted_repos(tree.get("repos")):
        body.append(_space({"path": root, "repos": tree.get("repos")}, chain=chain, title=root))
    body.extend(_space(n, chain=chain) for n in spaces)
    if not body:
        body.append('<p class="empty">No spaces yet.</p>')
    return "\n".join([
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="color-scheme" content="light dark">',
        f'<meta name="kilai-generated-at" content="{_e(generated_at)}">',
        f"<title>{_e(title)} · {_e(chain)}</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        "<main>",
        f'<header><h1>{_e(title)}</h1><div class="sub">kilai on <span class="mono">{_e(chain)}</span> · '
        f'<span class="mono">{_e(root)}</span></div></header>',
        *body,
        f'<footer class="meta">Generated <time datetime="{_e(generated_at)}">{_e(generated_at)}</time>. '
        f"Clone with the mnem git remote helper (<span class=\"mono\">git-remote-mnem</span>).</footer>",
        "</main>",
        "</body>",
        "</html>",
        "",
    ])


__all__ = ["render_index", "remote_of", "channel_of", "generated_at_of", "SHORT_SHA"]
