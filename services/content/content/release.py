"""The `release` record — a kuri-pinned, publisher-signed SNAPSHOT of a project at a version
(docs/naming-and-taxonomy.md §2/§7; net-new).

A release is the outcome-agnostic snapshot primitive: content-addressing doesn't care what the bytes are,
so an app package, a film cut, an album, or a site version are the SAME mechanism — tamper-proof,
pinnable, verifiable by kuri. It is the git-tag analog (kilai refs are the precedent), so a release record
lives **IN the project's primary book** at `/releases/<version>.yobj` — mirrors and installers verify it
*in-book*, and the publisher's `listing` (appstore.listing) points at it.

Book-local type (`/ytypes/release/`), validated through the one gate — the established define/file/list
pattern with strict validation. Fields: `version` (the id), `kuri` (the pinned snapshot), `signature`
(the publisher's signature over the snapshot), `publisher` (who signed), `outcome` = mode × genre (how the
release reaches its consumer; mode closed), `notes`, and `terms` (license/price — for acquirable media).
"""
from __future__ import annotations

import json
from typing import Any, Optional
from uuid import UUID, uuid5

from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .navigate import NotInTree
from .schema import validate_yobj

RELEASES_PREFIX = "/releases/"
RELEASE_YTYPE = "/ytypes/release/"
# mode = HOW the release reaches its consumer (docs §2) — mirrors app_registry.PROJECT_OUTCOME_MODES
# (physical), redefined here because content must not import physical. KEEP IN SYNC. genre stays OPEN.
RELEASE_MODES = ("install", "deploy", "acquire", "fork")
_UUID_NS = UUID("5e8d2c14-7a63-4b9f-8e05-1c2d3f4a5b6c")

_RELEASE_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "release", "label": "Release",
    "description": "Book-local: a kuri-pinned, publisher-signed snapshot of a project at a version — the "
                   "git-tag analog, filed in the project's primary book. version / kuri / signature / "
                   "publisher / outcome (mode×genre) / notes / terms (license for media).",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"version": {"type": "string"}, "kuri": {"type": "string"},
                              "signature": {"type": "string"}, "publisher": {"type": "string"},
                              "outcome": {"type": "object",
                                          "properties": {"mode": {"type": "string",
                                                                  "x:enum": list(RELEASE_MODES)},
                                                         "genre": {"type": "string"}},
                                          "required": ["mode"]},
                              "notes": {"type": "string"}, "terms": {"type": "object"}},
               "required": ["version", "kuri"]},
}


def _validate_outcome(outcome: Optional[dict]) -> Optional[dict]:
    """A release's outcome is `{mode, genre?}` — mode CLOSED (install|deploy|acquire|fork), genre OPEN."""
    if outcome is None:
        return None
    if not isinstance(outcome, dict):
        raise ValueError("outcome must be a {mode, genre} object")
    if outcome.get("mode") not in RELEASE_MODES:
        raise ValueError(f"outcome.mode={outcome.get('mode')!r} not in {RELEASE_MODES}")
    out: dict = {"mode": outcome["mode"]}
    genre = outcome.get("genre")
    if genre is not None:
        if not isinstance(genre, str):
            raise ValueError("outcome.genre must be a string (open metadata)")
        out["genre"] = genre
    return out


def build_release(version: str, kuri: str, *, signature: Optional[str] = None,
                  publisher: Optional[str] = None, outcome: Optional[dict] = None,
                  notes: Optional[str] = None, terms: Optional[dict] = None,
                  name: Optional[str] = None, label: Optional[str] = None,
                  description: Optional[str] = None) -> dict:
    """A schema-valid `release` — a kuri-pinned, publisher-signed snapshot (docs/naming-and-taxonomy.md §2).
    `version` + `kuri` are required (the pinned snapshot). `outcome` is `{mode, genre?}` (mode closed).
    `uuid` is deterministic on version, so re-cutting the same version supersedes its record."""
    if not str(version or "").strip():
        raise ValueError("a release requires a version")
    if not str(kuri or "").strip():
        raise ValueError("a release requires a kuri (the pinned snapshot)")
    outcome = _validate_outcome(outcome)
    yobj: dict = {
        "ytype": RELEASE_YTYPE, "ytype_label": "Release",
        "name": name or version, "label": label or version,
        "description": description or f"release {version} @ {kuri}",
        "uuid": str(uuid5(_UUID_NS, f"release:{version}")), "graph": [],
        "version": version, "kuri": kuri,
    }
    for k, v in (("signature", signature), ("publisher", publisher), ("outcome", outcome),
                 ("notes", notes), ("terms", terms)):
        if v is not None:
            yobj[k] = v
    return yobj


def _ensure_type(book: Any, *, key: bytes, signer: Any) -> None:
    try:
        book.resolve(local_type_path("release"))
    except NotInTree:
        define_local_type(book, _RELEASE_TYPE_DOC, key=key, signer=signer)


def release_path(version: str) -> str:
    return f"{RELEASES_PREFIX}{version}.yobj"


def file_release(book: Any, release: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base ⊕ release, book-local) + file the release at `/releases/<version>.yobj` in the
    project's primary book. Re-filing a version replaces it (supersede). Returns the leaf kuri."""
    _ensure_type(book, key=key, signer=signer)
    validate_yobj(release, require_schema=True, load=book_local_resolver(book, key=key))
    if release.get("outcome") is not None and release["outcome"].get("mode") not in RELEASE_MODES:
        raise ValueError("release has an unregistered outcome.mode")   # the wall, re-checked
    return book.file(release_path(release["version"]), json.dumps(release).encode("utf-8"),
                     key=key, signer=signer, ytype=RELEASE_YTYPE)


def list_releases(book: Any, *, key: bytes) -> list:
    """Every release filed in the book, version order."""
    releases = [read_record(book, path, key=key)
                for path, _k in book.walk() if path.startswith(RELEASES_PREFIX) and path.endswith(".yobj")]
    return sorted(releases, key=lambda r: r.get("version") or "")


def get_release(book: Any, version: str, *, key: bytes) -> dict:
    return read_record(book, release_path(version), key=key)
