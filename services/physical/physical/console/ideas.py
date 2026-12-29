"""What a person can do next with their archive: the page of ideas, and the few of them a deployment's page suggests.

The ideas are text (scenarios.json, which an AI coding tool reads too: see AGENTS.md). Nothing here runs, installs or
signs anything: a person copies an idea's text into their own chat. A suggestion comes only from what the page has already
read (the checklist, and the copies on hard drives), so showing one asks nobody anything.
"""
from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Optional

from . import checklist as cl
from .pages import ROOT, e, link_session

FILE = Path(__file__).with_name("scenarios.json")
TITLE = "What you can do next"
STATES = {"works": "Works today", "guided": "Your chat works it out with you", "idea": "An idea: not built yet"}
#: what `when` may name: each is worked out in `facts`
FACTS = ("no-namespace", "no-first-file", "no-service", "no-disk-copy", "bill-high")
HIGH_BILL = 100.0                   # US$ a month
MOST = 3
_ID = re.compile(r"[a-z][a-z0-9-]{0,40}")
_TEXT = ("title", "what", "asks_you", "prompt")
_KEYS = {"id", "group", "state", "when", "good_to_know", *_TEXT}


def _said(v: object) -> bool:
    return isinstance(v, str) and bool(v.strip())


def check(doc: object) -> dict:
    """The file as it must be, or ValueError with what is wrong."""
    if not isinstance(doc, dict) or set(doc) != {"about", "groups", "scenarios"} or not _said(doc["about"]) \
            or not isinstance(doc["groups"], list) or not isinstance(doc["scenarios"], list) or not doc["scenarios"]:
        raise ValueError("it is not about, groups and scenarios")
    groups, seen = set(), set()
    for g in doc["groups"]:
        if not isinstance(g, dict) or set(g) != {"id", "name"} or not all(map(_said, g.values())) or g["id"] in groups:
            raise ValueError(f"a group is wrong: {g!r}")
        groups.add(g["id"])
    for s in doc["scenarios"]:
        if not isinstance(s, dict) or set(s) != _KEYS:
            raise ValueError("a scenario has a field too many or too few")
        if not isinstance(s["id"], str) or not _ID.fullmatch(s["id"]) or s["id"] in seen:
            raise ValueError(f"an id is wrong or is there twice: {s['id']!r}")
        seen.add(s["id"])
        if not all(_said(s[k]) for k in (*_TEXT, "group", "state")) or s["group"] not in groups or s["state"] not in STATES:
            raise ValueError(f"{s['id']}: a text, its group or its state is wrong")
        if not isinstance(s["good_to_know"], list) or not all(map(_said, s["good_to_know"])):
            raise ValueError(f"{s['id']}: good_to_know is not a list of texts")
        if not isinstance(s["when"], list) or not all(w in FACTS for w in s["when"]):
            raise ValueError(f"{s['id']}: `when` names a fact this page does not know")
    return doc


@functools.lru_cache(maxsize=1)
def _read() -> dict:
    return check(json.loads(FILE.read_text(encoding="utf-8")))


def load() -> Optional[dict]:
    """The ideas, read once they could be read. None: the file is missing or not as it must be, and the page says so."""
    try:
        return _read()
    except (OSError, ValueError):
        return None


# ── which to suggest ───────────────────────────────────────────────────────────────────────────────────

def facts(c: Optional[dict], copies: Optional[cl.Reading]) -> set[str]:
    """What is so of this archive. Empty until every service runs, and while it is paused."""
    if c is None or not cl.complete(c):
        return set()
    step = {s["id"]: s["state"] for s in c["finish"]}
    k = copies.record if copies and not copies.error else None
    out = {
        "no-namespace": step.get("namespace") == "to_do", "no-first-file": step.get("first-file") == "to_do",
        # nothing says whether there is a service of the person's own: only not offered before there is a file
        "no-service": step.get("first-file") == "done",
        "no-disk-copy": k is not None and k["now"] is None and not any(d["last_copy"] for d in k["disks"]),
        "bill-high": c["monthly_usd"] is not None and c["monthly_usd"] >= HIGH_BILL}
    return {f for f in FACTS if out[f]}


def suggested(doc: dict, known: set[str]) -> list[dict]:
    return [s for s in doc["scenarios"] if known & set(s["when"])][:MOST]


# ── what is copied ─────────────────────────────────────────────────────────────────────────────────────

def prompt(s: dict, dep: str, project: Optional[str]) -> str:
    """What the person pastes: which archive, where its Archivist is, the rules, then the idea."""
    where = f', in the Google project {project}' if project else ""
    return (f'My mnem archive is "{dep}"{where}. The Archivist that runs it is in {ROOT} on this computer; read AGENTS.md '
            "there first. Skills named below are in that folder. Show me a plan before you do anything, and ask me before "
            "each step that costs money, signs, erases or changes who can see something. When something waits for me in my custodian console, open it "
            "in the browser panel for me; I decide there myself. Never ask for my recovery words."
            f'\n\n{s["prompt"]}')


# ── the page, and the section on the deployment's page ─────────────────────────────────────────────────

def _links(dep: str, rows: list[dict], page: str = "") -> str:
    """`page`: "" on the page of ideas itself."""
    return '<ul class="ideas-now">' + "".join(
        f'<li><a href="{e(page)}#{e(s["id"])}">{e(s["title"])}</a></li>' for s in rows) + "</ul>"


def next_part(dep: str, c: dict, copies: Optional[cl.Reading]) -> str:
    """The section on /d/<dep>. "" until every service runs, while it is paused, and when there are no ideas to show."""
    doc = load() if cl.complete(c) else None
    if doc is None:
        return ""
    page, rows = f"/d/{dep}/next", suggested(doc, facts(c, copies))
    return (f'<h2 id="next">{TITLE}</h2><p class="hint">Ideas to take to the AI coding tool you use.</p>'
            f'{_links(dep, rows, page) if rows else ""}<p><a id="all-ideas" href="{e(page)}">See all ideas</a></p>')


def _idea(s: dict, dep: str, project: Optional[str]) -> str:
    text = e(prompt(s, dep, project))
    know = "".join(f"<li>{e(x)}</li>" for x in s["good_to_know"])
    about = f'<span class="vh"> of {e(s["title"])}</span>'
    return (f'<article class="idea" id="{e(s["id"])}" tabindex="-1"><div class="idea-head"><h3>{e(s["title"])}</h3>'
            f'<p class="idea-state is-{e(s["state"])}">{e(STATES[s["state"]])}</p></div><p>{e(s["what"])}</p>'
            f'<details><summary>Details and text for your chat{about}</summary>'
            f'{f"<h4>Good to know</h4><ul>{know}</ul>" if know else ""}'
            f'<h4>What it asks of you</h4><p>{e(s["asks_you"])}</p><h4>Text for your chat</h4>'
            f'<div class="copy"><pre class="m prose">{text}</pre><button type="button" class="secondary" '
            f'data-copy="{text}">Copy<span class="vh"> the text: {e(s["title"])}</span></button></div></details></article>')


def next_page(dep: str, c: Optional[dict], copies: Optional[cl.Reading], *, csrf: str) -> str:
    """`c`: None when the deployment could not be read. The ideas are still there, without suggestions."""
    top = f'<div class="front"><p class="crumb"><a href="/d/{e(dep)}">{e(dep)}</a> › {TITLE}</p><h1>{TITLE}</h1>'
    doc = load()
    if doc is None:
        return (f'{top}<p class="notice">The ideas cannot be shown now. Your archive is not affected.</p>'
                f'{link_session(csrf)}</div>')
    rows = suggested(doc, facts(c, copies))
    now = f'<section><h2>Suggested for you now</h2>{_links(dep, rows)}</section>' if rows else ""
    project = c["project"] if c else None
    groups = []
    for g in doc["groups"]:
        inside = "".join(_idea(s, dep, project) for s in doc["scenarios"] if s["group"] == g["id"])
        groups.append(f'<section><h2>{e(g["name"])}</h2>{inside}</section>' if inside else "")
    return (f'{top}<p class="intro">Ideas for your archive. Pick one, copy its text, and paste it into the AI coding tool you use, '
            'such as Claude Code. It plans with you first and asks before anything that costs money, signs or erases.</p>'
            f'{now}{"".join(groups)}{link_session(csrf)}</div>')
