"""mnembyte.net "My files" (plan row A6, docs/mnembyte-net-plan.md): browse, preview and download the spaces a
signed-in person may read — their own, and each organisation's they belong to.

WHO MAY READ A SPACE, decided on every request:
  * a personal space — only its own person (the session's `sub` is the space's owner);
  * an organisation's space — a member whose CURRENT role there is owner, admin or member. The role is NOT the one
    the session cookie carries (that was true at sign-in, up to 8 hours ago): it is re-read from mnem.com through
    `roles` at most every `ROLE_TTL` seconds, so a person removed from an organisation loses its files within that,
    not at cookie expiry. `billing` reads no files. When the roles cannot be read, organisation spaces are refused
    (fail closed) and personal spaces still work.
  * anything else is 404 — the same answer as a space that does not exist. (When mnem.com cannot be read, an
    existing organisation space answers 503 where a made-up id answers 404: space ids are keyed HMACs, so only
    someone already holding an id learns that it exists — accepted, #997.)
  * a path is accepted only in its canonical form — the same `normalize_scope` the read links use: no `.`/`..`,
    no empty segment, and NO DOT-NAMED segment anywhere (a dot-folder such as `/.memory` or `/.sites` is drive
    bookkeeping, never a member's file).

A space is served only once it is `ready` (its book made, its key collected). The listing and the bytes go through
the drive's own `listing` and `serve` (the read-link paths), so every wall they hold — dot-names, withheld and
non-distributable items, bare records — holds here too. Pages are plain HTML: no script, the front door's CSP.
"""
from __future__ import annotations

import html
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import pages

ROLE_TTL = 300.0
READERS = ("owner", "admin", "member")


class RolesUnavailable(Exception):
    """mnem.com could not be asked who this person is in their organisations right now."""


def _e(s: Any) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


class RoleCache:
    """`orgs_of(sub) -> [{org_id, name, role}]` from mnem.com, kept per person for at most `ttl` seconds. A failed
    read is never cached as an answer, and an answer older than `ttl` is never used."""

    def __init__(self, fetch_orgs: Callable[[str], list], *, clock: Callable[[], float] = time.monotonic,
                 ttl: float = ROLE_TTL):
        self._fetch, self._clock, self.ttl = fetch_orgs, clock, float(ttl)
        self._held: dict = {}
        self._lock = threading.Lock()

    def orgs_of(self, sub: str) -> list:
        now = self._clock()
        with self._lock:
            got = self._held.get(sub)
            if got is not None and now - got[0] < self.ttl:
                return got[1]
        try:
            orgs = [o for o in (self._fetch(sub) or []) if isinstance(o, dict) and o.get("org_id")]
        except Exception as e:  # noqa: BLE001 — any failure to read is "unknown", never "no organisations"
            raise RolesUnavailable(str(e)) from e
        with self._lock:
            self._held[sub] = (now, orgs)
            if len(self._held) > 10000:                    # bounded: the oldest half goes
                for k, _ in sorted(self._held.items(), key=lambda kv: kv[1][0])[:5000]:
                    self._held.pop(k, None)
        return orgs

    def role(self, sub: str, org_id: str) -> Optional[str]:
        return next((o.get("role") for o in self.orgs_of(sub) if o.get("org_id") == org_id), None)


def issuer_orgs(door: Any, fetch: Callable, *, clock: Callable[[], float] = time.time) -> Callable[[str], list]:
    """The live `fetch_orgs`: mnem.com's `POST /oauth2/orgs` (mnem-cloud C2c), where this site proves itself exactly
    as at the token endpoint (`private_key_jwt`) and names the person by the `sub` mnem.com gave it."""
    import json
    import secrets

    from .front import ASSERTION_TYPE, sign_es256
    endpoint = door.issuer.rstrip("/") + "/oauth2/orgs"

    def fetch_orgs(sub: str) -> list:
        now = int(clock())
        assertion = sign_es256({"iss": door.client_id, "sub": door.client_id, "aud": endpoint, "iat": now,
                                "exp": now + 60, "jti": secrets.token_urlsafe(24)}, door.client_key,
                               kid=door.client_kid)
        form = urlencode({"sub": sub, "client_assertion_type": ASSERTION_TYPE,
                          "client_assertion": assertion}).encode()
        status, body = fetch("POST", endpoint, form, {"content-type": "application/x-www-form-urlencoded",
                                                      "accept": "application/json"})
        if status != 200:
            raise RolesUnavailable(f"mnem.com answered {status}")
        got = json.loads(body or b"{}")
        orgs = got.get("orgs") if isinstance(got, dict) else None
        if not isinstance(orgs, list):
            raise RolesUnavailable("mnem.com's answer named no organisations")
        return orgs
    return fetch_orgs


def files_roles_for(door: Any, fetch: Optional[Callable] = None) -> Optional[RoleCache]:
    """The organisation role source for A6, or None when this front door has no mnem.com issuer — a site that
    signs people in with its own password accounts (plan decision 12) has no mnem.com roles to read, so it serves
    personal spaces only, and never sends its own subjects to mnem.com. With an issuer, mnem.com's
    `POST /oauth2/orgs` (C2c) re-read through a RoleCache."""
    if getattr(door, "accounts", None) is not None:      # the site's own password accounts: never ask mnem.com
        return None
    if not getattr(door, "issuer", None) or not getattr(door, "client_key", None):
        return None
    if fetch is None:
        from .front import urllib_fetch as fetch
    return RoleCache(issuer_orgs(door, fetch))


def _size(n: Any) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def canonical(path: Any) -> Optional[str]:
    """The path if it is "/" or exactly what `drive_link.normalize_scope` makes of it; None otherwise."""
    if path == "/":
        return "/"
    from content import drive_link as dl
    try:
        return path if isinstance(path, str) and dl.normalize_scope(path) == path else None
    except Exception:  # noqa: BLE001 — ScopeError or anything unexpected: not a path we serve
        return None


def _crumbs(sid: str, path: str) -> str:
    parts = [p for p in path.split("/") if p]
    out = [f'<a href="/files/{_e(sid)}">top</a>']
    for i, p in enumerate(parts):
        sub = "/" + "/".join(parts[: i + 1])
        out.append(f'<a href="/files/{_e(sid)}?{urlencode({"path": sub})}">{_e(p)}</a>')
    return '<nav class="front-crumbs">' + " / ".join(out) + "</nav>"


def register_files(app: FastAPI, *, session_of: Callable[[Request], Optional[dict]], spaces: Any,
                   opener: Callable[[str, int], Any], listing: Callable[[Any, str, str], list],
                   serve: Callable[[Any, str, Request], Any], roles: Optional[RoleCache],
                   shell: Callable[[str, str], str], headers: Callable[[], dict],
                   inline_mimes: frozenset) -> None:
    from .spaces import ORG, PERSONAL, READY

    def page(title: str, body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(shell(title, body), status_code=status, headers=headers())

    def gone() -> HTMLResponse:
        return page("Not here", "<h1>Not here</h1><p>There is nothing at this address that you can open.</p>", 404)

    def may_read(session: dict, rec: dict) -> bool:
        """Raises RolesUnavailable for an organisation space whose roles cannot be read right now."""
        if rec.get("kind") == PERSONAL:
            return rec.get("owner") == session.get("sub")
        if rec.get("kind") == ORG and roles is not None:
            return roles.role(session.get("sub"), rec.get("owner")) in READERS
        return False

    def space(request: Request, sid: str):
        """(session, record, book) or a response to return instead."""
        session = session_of(request)
        if not session:
            return None, RedirectResponse("/signin", status_code=303, headers=headers())
        if not isinstance(sid, str) or len(sid) > 64 or not sid[:2] in ("p-", "o-"):
            return None, gone()
        try:
            from .spaces import space_path
            rec = spaces.registry().record(space_path(sid))
        except Exception:  # noqa: BLE001
            rec = None
        if not isinstance(rec, dict) or rec.get("space_id") != sid:
            return None, gone()
        try:
            if not may_read(session, rec):
                return None, gone()
        except RolesUnavailable:
            return None, page("Try again in a minute",
                              "<h1>Try again in a minute</h1><p>mnem.com could not tell us about your organisations "
                              "just now, so their files are not shown.</p>", 503)
        if rec.get("state") != READY:
            return None, page("Being prepared", "<h1>This space is being prepared</h1>"
                                                "<p>It takes a few minutes. Come back soon.</p>", 409)
        try:
            book = opener(rec["book_uuid"], int(rec["channel"]))
        except Exception:  # noqa: BLE001
            book = None
        if book is None:
            return None, page("Try again in a minute", "<h1>Try again in a minute</h1>"
                                                       "<p>This space cannot be opened right now.</p>", 503)
        return (session, rec, book), None

    @app.get("/files")
    def my_files(request: Request):
        session = session_of(request)
        if not session:
            return RedirectResponse("/signin", status_code=303, headers=headers())
        rows = []
        try:
            mine = spaces.get(PERSONAL, session.get("sub"))
        except Exception:  # noqa: BLE001 — a registry that cannot be read: say so, never a 500
            return page("Try again in a minute", "<h1>Try again in a minute</h1>"
                                                 "<p>Your spaces cannot be read right now.</p>", 503)
        if isinstance(mine, dict) and mine.get("state") == READY:
            rows.append(f'<li><a href="/files/{_e(mine["space_id"])}">Your files</a></li>')
        note = ""
        try:
            orgs = roles.orgs_of(session.get("sub")) if roles is not None else []
        except RolesUnavailable:
            orgs, note = [], ('<p class="front-note">Your organisations could not be read just now; '
                              'their files are not shown.</p>')
        for o in orgs:
            if o.get("role") not in READERS or not isinstance(o.get("org_id"), str):
                continue
            try:
                rec = spaces.get(ORG, o.get("org_id"))
            except Exception:  # noqa: BLE001 — one unreadable organisation never hides the others
                continue
            if isinstance(rec, dict) and rec.get("state") == READY:
                rows.append(f'<li><a href="/files/{_e(rec["space_id"])}">{_e(o.get("name") or "organisation")}'
                            f'</a> <span class="front-role">{_e(o.get("role"))}</span></li>')
        body = ("<h1>My files</h1>" + note + (f'<ul class="front-orgs">{"".join(rows)}</ul>' if rows else
                '<p class="front-note">No space is ready yet. Make yours on <a href="/">your drive</a>.</p>'))
        return page("My files", body)

    @app.get("/files/{sid}")
    def browse(sid: str, request: Request):
        got, refused = space(request, sid)
        if refused is not None:
            return refused
        _session, rec, book = got
        path = canonical(request.query_params.get("path") or "/")
        if path is None:
            return gone()
        try:
            items = listing(book, "/", path.rstrip("/") or "/")
        except Exception:  # noqa: BLE001 — a missing or hidden path reads as not-here
            return gone()
        lines = []
        for it in items:
            if it["type"] == "folder":
                lines.append(f'<li class="front-folder"><a href="/files/{_e(sid)}?{urlencode({"path": it["path"]})}">'
                             f'{_e(it["name"])}/</a></li>')
                continue
            q = urlencode({"path": it["path"]})
            view = (f' · <a href="/files/{_e(sid)}/d?{q}&amp;inline=1">view</a>'
                    if pages.file_mime(it.get("mime"), it["name"]) in inline_mimes else "")
            lines.append(f'<li><a href="/files/{_e(sid)}/d?{q}">{_e(it["name"])}</a> '
                         f'<span class="front-note">{_e(_size(it.get("size")))}</span>{view}</li>')
        title = "Your files" if rec.get("kind") == PERSONAL else "Organisation files"
        body = (f"<h1>{_e(title)}</h1>" + _crumbs(sid, path)
                + (f'<ul class="front-files">{"".join(lines)}</ul>' if lines else
                   '<p class="front-note">This folder is empty.</p>'))
        return page(title, body)

    @app.get("/files/{sid}/d")
    def download(sid: str, request: Request):
        got, refused = space(request, sid)
        if refused is not None:
            return refused
        _session, _rec, book = got
        path = canonical(request.query_params.get("path") or "")
        if path is None or path == "/":
            return gone()
        out = serve(book, path, request)
        return out if out is not None else gone()


def quote_path(p: str) -> str:
    return quote(p, safe="/")
