"""mnem.com sitegen — the catalog rendered into a canvas site (APP-1 of catalog v2; the P3/P4
bridge of docs/mnem-platform-plan.md).

The informational website is GENERATED from the registry: every card (`content.appstore`) becomes
a page answering the four questions — **what · for who · how difficult · how costly** — plus its
provocations (each one a chat prompt the visitor can take into mnem: "install and provoke it");
section pages (/pages/skills, /pages/services, …) list their tier. The output is a plain canvas
site book, so mnem.com ships on the same engine it advertises: publish it with
`publish_application`, serve it with the canvas container, kill the server and lose nothing.

Everything rendered from card DATA is escaped (cards are yObjs, not trusted markup). Regeneration
is idempotent: same catalog → same pages (put_page supersedes in place).
"""
from __future__ import annotations

import html as _html
import re as _re
from typing import Any, Optional

from . import canvas

_SLUG_NONWORD = _re.compile(r"[^a-z0-9]+")

# tier → (section slug, section title, the intro line)
SECTIONS = {
    "skill": ("skills", "Skills — the store",
              "What you install. Invoked in chat; each one drives books you own."),
    "service": ("services", "Services",
                "Headless workers your custodian runs — what the skills stand on."),
    "application": ("applications", "Applications",
                    "Websites served from books, hosted on subdomains by your custodian."),
    "widget": ("widgets", "Widgets",
               "Small surfaces that live on your device's home screen — one glance at a book."),
    "platform": ("platforms", "Platforms",
                 "Multi-user surfaces a custodian hosts — one medium each (tv, radio, podcasts, …)."),
}


def _device_badges(card: dict) -> str:
    """The DEVICE facet: where a card runs (ios/macos/…), escaped. Empty when a card names none."""
    devices = card.get("platforms") or []
    return f' <small>[{_html.escape(" · ".join(devices))}]</small>' if devices else ""


def card_slug(card: dict) -> str:
    """A canvas-legal slug (`^[a-z0-9][a-z0-9-]*$`) from id + name. Any non-word run collapses to a
    single hyphen, so names with spaces or dots ('timeline glance', 'mnem.com') stay valid."""
    raw = f"{card['app_id']}-{card['name']}".lower()
    return _SLUG_NONWORD.sub("-", raw).strip("-")


def card_page_html(card: dict) -> str:
    """One card → its page body: the four questions, provocations, wiring facts. All escaped."""
    e = _html.escape

    def block(q: str, body: str) -> str:
        return f"<section><h3>{e(q)}</h3><p>{e(body)}</p></section>" if body else ""

    parts = [f"<p><em>{e(card.get('tagline') or '')}</em></p>",
             block("What", card.get("what") or ""),
             block("For who", card.get("for_who") or "")]
    d = card.get("difficulty") or {}
    if d:
        req = ", ".join(d.get("requires") or [])
        parts.append(block("How difficult", f"{d.get('setup') or ''}"
                                            + (f" — requires: {req}" if req else "")))
    c = card.get("cost") or {}
    if c:
        parts.append(block("How costly", c.get("model") or ""))
    provs = card.get("provocations") or []
    if provs:
        items = "".join(f"<li><code>{e(p)}</code></li>" for p in provs)
        parts.append(f"<section><h3>Provoke it</h3><p>Ask it more — take any of these into "
                     f"mnem, then install it:</p><ul>{items}</ul></section>")
    facts = []
    for label, key in (("status", "status"), ("home", "home"), ("skill", "skill")):
        if card.get(key):
            facts.append(f"{label}: {e(str(card[key]))}")
    if card.get("filers"):
        facts.append("filers: " + e(", ".join(card["filers"])))
    if card.get("platforms"):
        facts.append("runs on: " + e(", ".join(card["platforms"])))
    if facts:
        parts.append(f"<p><small>{' · '.join(facts)}</small></p>")
    return "".join(parts)


def section_page_html(kind: str, cards: list) -> str:
    """A tier's listing page: every card in that tier, linked, with its tagline."""
    e = _html.escape
    _slug, _title, intro = SECTIONS[kind]
    from urllib.parse import quote
    rows = "".join(
        f'<li><a href="/pages/{quote(card_slug(c), safe="")}"><b>{e(c["name"])}</b></a>'
        f' — {e(c.get("tagline") or "")} <small>[{e(c.get("status") or "")}]</small>'
        f'{_device_badges(c)}</li>'
        for c in cards if c.get("kind") == kind)
    return f"<p>{e(intro)}</p><ul>{rows or '<li>coming soon</li>'}</ul>"


HOME_HTML = """
<section>
 <h2>Your books. Your apps. Your chain.</h2>
 <p>mnem is one installed app over an archive <em>you</em> own: every photo, page, project and
 conversation lives sealed in your own <b>books</b>, anchored on your own chain — not on someone
 else's server. Apps are <b>skills</b> you install from the store inside mnem; the services they
 need are run for you by your <b>custodian</b> (or by you, if you are one).</p>
</section>
<section>
 <h3>How it feels</h3>
 <ul>
  <li><b>Share photos to mnem</b> → they land on a timeline you own (<a href="/pages/skl-1-kodi">kodi</a>),
      with the metadata policy <em>you</em> chose.</li>
  <li><b>Say "start a timeline for the renovation"</b> → a new book, its own folder format, its own access.</li>
  <li><b>Publish a site</b> → a subdomain serving straight from a book
      (<a href="/pages/skl-5-canvas">canvas</a>) — kill the server, lose nothing.</li>
  <li><b>Set chosen work free</b> → verifiable bundles on IPFS
      (<a href="/pages/skl-6-publisher">publisher</a>), remembered forever by your book.</li>
 </ul>
</section>
<section>
 <h3>The catalog</h3>
 <p><a href="/pages/skills">Skills</a> — what you install ·
    <a href="/pages/services">Services</a> — what custodians run ·
    <a href="/pages/applications">Applications</a> — sites served from books ·
    <a href="/pages/widgets">Widgets</a> — a glance on your device ·
    <a href="/pages/platforms">Platforms</a> — shared surfaces.</p>
 <p>Every page here answers the same four questions — <em>what · for who · how difficult · how
 costly</em> — and invites a fifth move: <b>provoke it</b>. Ask the app anything before you
 install it.</p>
</section>
<section><p><a href="/pages/how-it-works">How it works, honestly →</a></p></section>
"""

HOW_HTML = """
<section>
 <h3>The book is the truth</h3>
 <p>Everything you make is content-addressed, sealed, and filed into a book — a Merkle tree whose
 single root hash is anchored on your chain. Servers are disposable renderers over books: any
 process can die and a fresh one rebuilds, byte-identical, from the anchored root. We test this
 property, live, before we call anything done.</p>
</section>
<section>
 <h3>Sealed means sealed</h3>
 <p>Bytes are encrypted at rest; gateways move ciphertext only. Reading takes three separate
 gates — identity, an on-chain permission, and the content key. Metadata is a policy you hold:
 what a photo keeps is decided at ingest (MP), and what ever leaves a book is a second, explicit
 decision at egress (EP). Publishing to the public web requires a stated redaction note.</p>
</section>
<section>
 <h3>Custodians run, operators own</h3>
 <p>A custodian runs the infrastructure — storage, gateways, sites — and every service they run is
 recorded in their own book the moment it exists (no orphaned cloud). You see everything you
 initiated and control it by request; they see their whole fleet. Costs stay honest: bring your
 own cloud project and pay your provider directly.</p>
</section>
<section><p><a href="/">← home</a></p></section>
"""


def generate_store_site(book: Any, cards: list, *, key: bytes, signer: Any,
                        title: str = "mnem — your books, your apps",
                        domain: "str | None" = None, footer: "str | None" = None) -> dict:
    """Render the whole catalog into `book` as a canvas site: section pages first (the nav), then
    one page per card. Idempotent — rerun after any registry change and the site follows. Returns
    the site manifest.

    The footer is DOMAIN-DRIVEN, not hardcoded: pass the rendering archive's `domain` (its custodian
    `default_domain`) and the footer reads `<domain> — generated from the registry`; pass neither and it
    falls back to a neutral `generated from the registry` (no `mnem.com` baked into another archive's site).
    An explicit `footer` still wins. So mnem's own catalog renders identically with `domain="mnem.com"`, but
    a different archive's catalog no longer inherits mnem.com."""
    if footer is None:
        footer = f"{domain} — generated from the registry" if domain else "generated from the registry"
    try:
        canvas.read_manifest(book, key=key)
    except ValueError:
        canvas.start_site(book, title=title, footer=footer, key=key, signer=signer)
    canvas.put_page(book, "home", HOME_HTML, title="Home", position=0, key=key, signer=signer)
    for kind, (slug, sec_title, _intro) in SECTIONS.items():
        canvas.put_page(book, slug, section_page_html(kind, cards), title=sec_title,
                        key=key, signer=signer)
    canvas.put_page(book, "how-it-works", HOW_HTML, title="How it works", key=key, signer=signer)
    # one page PER CARD, but kept OUT of the top nav (reachable from its section listing) so the
    # header stays six clean items instead of one-per-card.
    for c in cards:
        canvas.put_page(book, card_slug(c), card_page_html(c),
                        title=f"{c['name']} ({c['app_id']})", key=key, signer=signer, nav=False)
    return canvas.read_manifest(book, key=key)
