"""Websites as folders — the records behind a site that boots from one folder kuri (W1,
docs/websites-build-plan.md).

A site is a FOLDER of an actant's book, served as `content.applied` of that folder. Three book-local types:

  * `site_ref` — a yObj inside a draft (`hero.jpg.yobj`) that applies to ANOTHER file of the same book. It
    carries the target's leaf KURI (so the draft folder's kuri pins what the ref shows) and its path
    (provenance, and how the concierge re-points it). The target is validated when the ref is written
    (`check_ref_target` + the writer confirming the kuri is the leaf at that path); `applied.plan` refuses a
    ref to a ref and a target whose source is another book's.
  * `website` — the authority for one site, at `/.sites/<ss>/<slug>/site.yobj` in the same book (like a
    drive link's record under `/.links/`): its draft folder, its releases (each a pinned folder kuri), which
    release is live, its status and its custom domains. Publishing records the draft folder's kuri; nothing
    is copied. Rollback points `current` at an earlier release.
  * `link_card` — one magic link as the actant's dashboard shows it, issued or encountered.

And the serving vocabulary: `site_mime(path)` — the MIME a site host may serve INLINE (by extension, a fixed
allow-list); anything else is an attachment.

This is not `content.canvas` (APP-5), where a whole BOOK is a site rendered from HTML fragments in a layout;
a folder site serves its applied files as they are. Canvas's `publish_application` request is the precedent
a custom domain reuses.
"""
from __future__ import annotations

import posixpath
import re
from typing import Optional
from uuid import UUID, uuid5

from .drive_link import normalize_scope, within_scope
from .schema import validate_yobj_strict, ytype_name

SITE_REF_YTYPE = "/ytypes/site_ref/"
WEBSITE_YTYPE = "/ytypes/website/"
LINK_CARD_YTYPE = "/ytypes/link_card/"
SITES_FOLDER = ".sites"

DRAFT, REVIEW, PUBLISHED, PAUSED, ARCHIVED = "draft", "review", "published", "paused", "archived"
STATUSES = (DRAFT, REVIEW, PUBLISHED, PAUSED, ARCHIVED)
_TRANSITIONS = {
    DRAFT: {REVIEW, ARCHIVED},
    REVIEW: {DRAFT, ARCHIVED},                    # → published only through `publish`
    PUBLISHED: {PAUSED, ARCHIVED},
    PAUSED: {PUBLISHED, ARCHIVED},                # resuming re-serves `current`; it publishes nothing new
    ARCHIVED: set(),
}
DOMAIN_STATUSES = ("requested", "verifying", "live", "removed")
_DOMAIN_TRANSITIONS = {"requested": {"verifying", "removed"}, "verifying": {"live", "requested", "removed"},
                       "live": {"removed"}, "removed": set()}       # a removed domain is re-REQUESTED
LINK_RELATIONS = ("issued", "encountered")
LINK_STATUSES = ("active", "expired", "revoked")

# A slug is a DNS label (it becomes `<slug>.sites.<apex>`); `d-` is the draft-host prefix, and a few labels
# name infrastructure rather than a site.
_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
RESERVED_SLUGS = frozenset({"www", "api", "mail", "admin", "app", "sites", "drive", "mnembyte", "static",
                            "assets", "cdn", "status"})
_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
_KURI_RE = re.compile(r"^blake3://[0-9a-f]{64}$")
_UUID_NS = UUID("0b6f3a52-8e1d-4c7a-a2f4-5d93e17c6b08")

# Served INLINE on a site host; every other extension is served as an attachment.
SITE_INLINE_MIME = {
    "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8", "css": "text/css; charset=utf-8",
    "js": "text/javascript; charset=utf-8", "mjs": "text/javascript; charset=utf-8",
    "json": "application/json", "txt": "text/plain; charset=utf-8", "md": "text/plain; charset=utf-8",
    "xml": "application/xml", "svg": "image/svg+xml", "png": "image/png", "jpg": "image/jpeg",
    "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "avif": "image/avif", "ico": "image/x-icon",
    "mp4": "video/mp4", "webm": "video/webm", "mp3": "audio/mpeg", "ogg": "audio/ogg", "wav": "audio/wav",
    "woff2": "font/woff2", "woff": "font/woff", "pdf": "application/pdf", "webmanifest": "application/manifest+json",
    "glb": "model/gltf-binary", "gltf": "model/gltf+json",
}


def site_mime(path: str) -> tuple:
    """`(mime, inline)` for a path a site host serves: the allow-list's type inline, else an attachment."""
    ext = posixpath.basename(path).rsplit(".", 1)[-1].lower() if "." in posixpath.basename(path) else ""
    mime = SITE_INLINE_MIME.get(ext)
    return (mime, True) if mime else ("application/octet-stream", False)


def check_slug(slug: str) -> str:
    s = str(slug or "")
    if not _SLUG_RE.match(s) or s.startswith("d-") or s in RESERVED_SLUGS or s[2:4] == "--":
        raise ValueError(f"{slug!r} is not a site name — lowercase letters, digits and inner hyphens, up to 63; "
                         f"not starting d-, no '--' in positions 3-4 (punycode look-alikes), "
                         f"not one of {sorted(RESERVED_SLUGS)}")
    return s


def check_domain(name: str, *, platform=()) -> str:
    """A custom domain, lowercased. `platform` names the tenant's own apexes (`example.org`): neither they nor
    any name under them can be a site's custom domain — those hosts are the platform's."""
    d = str(name or "").strip().lower().rstrip(".")
    if not _DOMAIN_RE.match(d):
        raise ValueError(f"{name!r} is not a domain name")
    for apex in platform:
        a = str(apex).strip().lower().strip(".")
        if a and (d == a or d.endswith("." + a)):
            raise ValueError(f"{d} is the platform's own name, not a custom domain")
    return d


def website_path(slug: str) -> str:
    s = check_slug(slug)
    return f"/{SITES_FOLDER}/{s[:2]}/{s}/site.yobj"


def check_ref_target(target_path: str, *, scopes) -> str:
    """The normalized target of a ref, or ValueError: absolute, no `.`/`..`/dot segment, within one of
    `scopes` (the actant's own subtree, the project's Shareable paths).

    The WRITER's duties — all at write time, because a ref carries its target out of the target's folder and
    the serving side judges only the draft's: (1) this check; (2) the kuri it records IS the leaf at
    `target_path` in the live tree; (3) that leaf is not itself a `site_ref`; (4) `target_distributable` over
    the TARGET's folder is True. `applied.plan` re-checks at apply time only what it can without the target's
    folder: same book, no chain, a plain path, not a folder listing, and the target record's own
    `non_distributable`."""
    if not isinstance(target_path, str) or not target_path.startswith("/"):
        raise ValueError(f"a ref's target is an absolute path in this book, got {target_path!r}")
    if isinstance(scopes, (str, bytes)) or not scopes:
        raise ValueError("scopes is a non-empty list of folders, never a bare string")
    p = normalize_scope(target_path)              # raises on empty, `.`/`..`, dot segments, control characters
    if not any(within_scope(p, normalize_scope(s)) for s in scopes):
        raise ValueError(f"{p} is outside what this site may show")
    return p


def target_distributable(target_name: str, folder_names, records, licences=None) -> bool:
    """May a ref show `target_name`, judged in its OWN folder exactly as the drive's read links judge it?
    `folder_names` are the target folder's leaf names, `records` its parsed `.yobj` leaves, `licences` its
    `*.license.md` texts (`content.distributable.withheld`). The caller passes a complete reading or answers
    False itself: a folder it could not read whole is a folder nothing is shown from. `target_name` may be the
    leaf name (`talk.mp4.yobj`) or the applied name (`talk.mp4`) — `distributable` judges by base name — and a
    name the folder list lacks is judged as if listed (`distributable.is_distributable`), never waved through."""
    from . import distributable
    return distributable.is_distributable(target_name, list(folder_names), dict(records or {}), dict(licences or {}))


def _check_kuri(kuri: str, what: str) -> str:
    if not isinstance(kuri, str) or not _KURI_RE.match(kuri):
        raise ValueError(f"{what} must be a blake3:// kuri, got {kuri!r}")
    return kuri


def _iso_ok(s: str, what: str) -> str:
    if not isinstance(s, str) or not re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$", s):
        raise ValueError(f"{what} is an ISO 8601 UTC instant, got {s!r}")
    return s


def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _doc(name: str, label: str, description: str, properties: dict, required: list) -> dict:
    return {"$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
            "$role": "type-definition", "name": name, "label": label, "description": description,
            "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
            "definition": {"predicateGroups": {}},
            "schema": {"type": "object", "properties": properties, "required": required}}


SITE_REF_LOCAL_TYPE: dict = _doc(
    "site_ref", "Site reference",
    "A file of a site draft that applies to another file of the same book: `target_kuri` pins what it shows, "
    "`target_path` says where it came from. Book-local — the site engine's own vocabulary.",
    {"target_kuri": _s("the target LEAF's kuri at the time the ref was written"),
     "target_path": _s("the target's absolute path in this book (provenance)"),
     "created_at": _s("ISO 8601"), "created_by": _s("who wrote the ref — the concierge's mail id, an operator")},
    ["target_kuri", "target_path", "created_at"])

WEBSITE_LOCAL_TYPE: dict = _doc(
    "website", "Website",
    "One website made from a folder of this book: its draft folder, its releases (each a pinned folder kuri), "
    "which release is live, its status and custom domains. The authority a site host agrees with. Book-local.",
    {"slug": _s("the site's name — its host label"), "title": _s("a human title"),
     "owner": _s("the actant's ss58 address — attribution, never permission"),
     "status": {"type": "string", "enum": list(STATUSES)},
     "draft_path": _s("the draft folder (absolute path in this book)"),
     "releases": {"type": "array", "items": {"type": "object", "properties": {
         "folder_kuri": _s("the draft folder's kuri at publish"), "at": _s("ISO 8601"), "by": _s("who"),
         "note": _s("what changed")}, "required": ["folder_kuri", "at"]}},
     "current": {"type": "integer", "minimum": 0, "description": "the live release's index"},
     "domains": {"type": "array", "items": {"type": "object", "properties": {
         "name": _s("a custom domain"), "status": {"type": "string", "enum": list(DOMAIN_STATUSES)}},
         "required": ["name", "status"]}},
     "feedback": {"type": "array", "items": {"type": "string"}, "description": "mail thread ids of feedback"},
     "created_at": _s("ISO 8601"), "created_by": _s("who"), "updated_at": _s("ISO 8601")},
    ["slug", "owner", "status", "draft_path", "created_at"])

LINK_CARD_LOCAL_TYPE: dict = _doc(
    "link_card", "Link card",
    "One magic link as an actant's dashboard shows it — one they issued or one they encountered: where it "
    "opens, what it shows (for a person and for an agent), on which chain, until when. Never the token of a "
    "read link issued to someone else. Book-local.",
    {"relation": {"type": "string", "enum": list(LINK_RELATIONS)},
     "jti": _s("the link's id"), "host": _s("the host it opens on (a site host or the drive)"),
     "rendered_human": _s("what a person sees there, in a line"),
     "rendered_agent": _s("what an agent finds there, in a line"),
     "book_uuid": _s("the book"), "channel": {"type": "integer"}, "folder": _s("the folder it opens"),
     "deployment": _s("the chain deployment name"), "genesis": _s("the chain's genesis hash"),
     "mode": {"type": "string", "enum": ["upload", "read", "site"]}, "expires_at": _s("ISO 8601, or absent"),
     "for": _s("who it was made for"), "status": {"type": "string", "enum": list(LINK_STATUSES)},
     "recorded_at": _s("ISO 8601")},
    ["relation", "jti", "book_uuid", "channel", "folder", "mode", "recorded_at"])

LOCAL_TYPES: tuple = (SITE_REF_LOCAL_TYPE, WEBSITE_LOCAL_TYPE, LINK_CARD_LOCAL_TYPE)


def resolver(fallback=None):
    """Local-first type loading for `validate_yobj(load=…)` — this module's docs, then `fallback`."""
    from .schema import _load as _load_global
    own = {d["name"]: d for d in LOCAL_TYPES}

    def load(name: str) -> dict:
        doc = own.get(ytype_name(name))
        if doc is not None:
            return doc
        return fallback(name) if fallback is not None else _load_global(ytype_name(name))
    return load


def is_site_ref(rec) -> bool:
    return isinstance(rec, dict) and ytype_name(str(rec.get("ytype") or "")) == "site_ref"


def build_site_ref(*, book_uuid: str, target_path: str, target_kuri: str, scopes, now: str,
                   by: Optional[str] = None) -> dict:
    p = check_ref_target(target_path, scopes=scopes)
    rec = {"ytype": SITE_REF_YTYPE, "ytype_label": "Site reference", "name": posixpath.basename(p),
           "label": posixpath.basename(p), "description": f"shows {p}",
           "uuid": str(uuid5(_UUID_NS, f"ref|{book_uuid}|{p}|{target_kuri}")), "graph": [],
           "target_kuri": _check_kuri(target_kuri, "target_kuri"), "target_path": p,
           "created_at": _iso_ok(now, "now")}
    if by:
        rec["created_by"] = str(by)[:500]
    validate_yobj_strict(rec, load=resolver())
    return rec


def build_website(*, book_uuid: str, slug: str, owner: str, draft_path: str, now: str, title: Optional[str] = None,
                  by: Optional[str] = None) -> dict:
    s = check_slug(slug)
    draft = normalize_scope(draft_path)
    if any(seg.startswith(".") for seg in draft.strip("/").split("/")):
        raise ValueError("a draft folder is never a dot-folder")
    rec = {"ytype": WEBSITE_YTYPE, "ytype_label": "Website", "name": s, "label": title or s,
           "description": f"the website {s}, drafted in {draft}",
           "uuid": str(uuid5(_UUID_NS, f"site|{book_uuid}|{s}")), "graph": [],
           "slug": s, "owner": str(owner), "status": DRAFT, "draft_path": draft, "releases": [], "domains": [],
           "feedback": [], "created_at": _iso_ok(now, "now"), "updated_at": now}
    if title:
        rec["title"] = str(title)[:200]
    if by:
        rec["created_by"] = str(by)[:500]
    validate_yobj_strict(rec, load=resolver())
    return rec


def _next(rec: dict, now: str, **changes) -> dict:
    out = {**rec, **changes, "updated_at": _iso_ok(now, "now")}
    validate_yobj_strict(out, load=resolver())
    return out


def publish(rec: dict, *, folder_kuri: str, now: str, by: Optional[str] = None, note: Optional[str] = None) -> dict:
    """A new release pinning `folder_kuri` (the draft folder's kuri NOW) and made live. Refused for an
    archived site, for a PAUSED one (a pause is a hold — resume it explicitly first), and for the kuri already
    live (nothing would change)."""
    if rec.get("status") == ARCHIVED:
        raise ValueError("an archived site is not published again — start a new one")
    if rec.get("status") == PAUSED:
        raise ValueError("a paused site is not published — a pause is a hold (a takedown is one); resume it "
                         "first, explicitly")
    _check_kuri(folder_kuri, "folder_kuri")
    releases = list(rec.get("releases") or [])
    cur = _current(rec)
    if cur is not None and cur["folder_kuri"] == folder_kuri:
        raise ValueError("that release is already live — nothing changed in the draft")
    rel = {"folder_kuri": folder_kuri, "at": _iso_ok(now, "now")}
    if by:
        rel["by"] = str(by)[:500]
    if note:
        rel["note"] = str(note)[:500]
    releases.append(rel)
    return _next(rec, now, releases=releases, current=len(releases) - 1, status=PUBLISHED)


def rollback(rec: dict, *, to: int, now: str) -> dict:
    releases = rec.get("releases") or []
    if not isinstance(to, int) or isinstance(to, bool) or not 0 <= to < len(releases):
        raise ValueError(f"no release {to!r} (this site has {len(releases)})")
    if rec.get("status") not in (PUBLISHED, PAUSED):
        raise ValueError("only a published or paused site rolls back")
    return _next(rec, now, current=to)


def set_status(rec: dict, status: str, *, now: str) -> dict:
    cur = rec.get("status")
    if status not in _TRANSITIONS.get(cur, set()):
        raise ValueError(f"a {cur} site does not become {status}")
    if status == PUBLISHED and not rec.get("releases"):
        raise ValueError("a site with no release cannot be resumed")
    return _next(rec, now, status=status)


def _current(rec: dict) -> Optional[dict]:
    """The release `current` points at, or None — a missing, non-integer or out-of-range `current` points
    at nothing (a hand-edited record must not crash a host or serve a release nobody chose)."""
    releases = rec.get("releases") or []
    cur = rec.get("current", 0)
    if not releases or isinstance(cur, bool) or not isinstance(cur, int) or not 0 <= cur < len(releases):
        return None
    return releases[cur]


def live_kuri(rec: dict) -> Optional[str]:
    """The folder kuri a published host serves, or None (not published, paused, archived, no valid release)."""
    if rec.get("status") != PUBLISHED:
        return None
    cur = _current(rec)
    return cur["folder_kuri"] if cur else None


def request_domain(rec: dict, name: str, *, now: str, platform=()) -> dict:
    d = check_domain(name, platform=platform)
    have = [x for x in rec.get("domains") or [] if x["name"] == d]
    if have and have[0]["status"] != "removed":
        raise ValueError(f"{d} is already {have[0]['status']} on this site")
    domains = [x for x in rec.get("domains") or [] if x["name"] != d]
    domains.append({"name": d, "status": "requested"})
    return _next(rec, now, domains=domains)


def set_domain_status(rec: dict, name: str, status: str, *, now: str) -> dict:
    if status not in DOMAIN_STATUSES:
        raise ValueError(f"a domain is one of {DOMAIN_STATUSES}")
    d = check_domain(name)
    domains = [dict(x) for x in rec.get("domains") or []]
    hit = [x for x in domains if x["name"] == d]
    if not hit:
        raise ValueError(f"{d} was never requested for this site")
    if status not in _DOMAIN_TRANSITIONS.get(hit[0].get("status"), set()):
        raise ValueError(f"a {hit[0].get('status')} domain does not become {status}")
    hit[0]["status"] = status
    return _next(rec, now, domains=domains)


def build_link_card(*, relation: str, jti: str, book_uuid: str, channel: int, folder: str, mode: str,
                    now: str, host: Optional[str] = None, rendered_human: Optional[str] = None,
                    rendered_agent: Optional[str] = None, deployment: Optional[str] = None,
                    genesis: Optional[str] = None, expires_at: Optional[str] = None, for_: Optional[str] = None,
                    status: str = "active") -> dict:
    rec = {"ytype": LINK_CARD_YTYPE, "ytype_label": "Link card", "name": jti, "label": f"{mode} — {folder}",
           "description": rendered_human or f"a {mode} link to {folder}",
           "uuid": str(uuid5(_UUID_NS, f"card|{relation}|{book_uuid}|{jti}")), "graph": [],
           "relation": relation, "jti": jti, "book_uuid": str(book_uuid), "channel": int(channel),
           "folder": normalize_scope(folder), "mode": mode, "status": status, "recorded_at": _iso_ok(now, "now")}
    for k, v in (("host", host), ("rendered_human", rendered_human), ("rendered_agent", rendered_agent),
                 ("deployment", deployment), ("genesis", genesis), ("for", for_)):
        if v:
            rec[k] = str(v)[:500]
    if expires_at:
        rec["expires_at"] = _iso_ok(expires_at, "expires_at")
    validate_yobj_strict(rec, load=resolver())
    return rec
