"""N2: the person's slug and default namespace `parann/<archive>/<slug>/`
(docs/design/archive-setup-and-local-custodian.md §3A.2 to §3A.3).

PURE. Nothing here reads or writes a book, a ledger, a chain or a key; the caller passes in the slugs already taken
under the parent. It computes, checks and words; the filing (`create_namespace`, the seat) is another row (N3).

THE RULES, each one a refusal that names itself (`SlugRefused`, a ValueError):
  * SHAPE: lowercase ASCII letters, digits and hyphens; no leading or trailing hyphen; at most `MAX_SLUG_LEN` (40,
    the namespace segment limit of `standing_rules.namespace_segments`) and at least `MIN_SLUG_LEN` (2) characters;
    not all digits (an all-digit segment reads as a channel in a `metarium://` link).
  * RESERVED: the plan's names (`RESERVED_SLUGS`), the book names no standing rule may auto-create
    (`standing_rules.RESERVED_BOOK_NAMES`) and the nickname floor with its look-alike check
    (`content.nicknames.is_reserved`: `kilai` is refused as `ki1ai`, `k1lai`, `kiIai`).
  * UNIQUE: a slug already under `parann/<archive>/` is refused. `propose_slug` proposes the next free suffix
    (`ana` then `ana-2`), never overwrites and never picks one for the person: the chat shows it and the person
    confirms (`confirmation_text`).
  * THE PATH: `person_namespace_path` builds `/parann/<archive>/<slug>` and passes it through
    `app_registry.validate_namespace_path` and `standing_rules.namespace_segments`.
  * PERMANENT: a slug is never edited. `rename_plan` is a NEW namespace and a NEW seat, with the old one kept
    read-only; it never moves or renames a path records already point at.

The minimum length of 2 is this row's own choice (the plan names no minimum): a one-letter folder invites
collisions and is unreadable in a path. Change `MIN_SLUG_LEN` and its test together.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

PARENT_ROOT = "parann"
MIN_SLUG_LEN = 2
MAX_SLUG_LEN = 40
MAX_SUFFIX = 99            # `ana-2` .. `ana-99`; past that the person picks another name

#: §3A.3: the names a person's folder may never take, beside the nickname floor and the book names below.
RESERVED_SLUGS = frozenset({"parann", "kilai", "system", "apps", "security", "entities", "directory", "admin"})

_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)   # the console directory's rule: no double hyphen


class SlugRefused(ValueError):
    """A slug the rules refuse; the message is what the chat tells the person."""


def _nicknames():
    try:
        from content import nicknames  # noqa: PLC0415 — the nickname floor lives in content
    except ImportError as exc:  # fail closed: without the floor a reserved name or look-alike cannot be ruled out
        raise SlugRefused("the reserved-name floor (content.nicknames) is not installed here, so the slug cannot "
                          "be checked; nothing is filed") from exc
    return nicknames


def _reserved_names() -> frozenset:
    from .standing_rules import RESERVED_BOOK_NAMES  # noqa: PLC0415 — pure, lazy (keeps the import graph as it was)
    return RESERVED_SLUGS | frozenset(RESERVED_BOOK_NAMES) | frozenset(_nicknames().RESERVED_FLOOR)


def _look_alike_of_reserved(slug: str) -> bool:
    return bool(_nicknames().is_reserved(slug, extra=_reserved_names()))


def _look_alike_of_taken(slug: str, taken: Iterable[str]) -> bool:
    keys = _nicknames().skeleton(slug)
    return any(keys & _nicknames().skeleton(t) for t in taken if isinstance(t, str))


def derive_slug(source: Any) -> str:
    """A slug from a name or an email address: the local part of an email (a `+tag` dropped), ASCII-folded,
    lowercase, every run of other characters one hyphen, trimmed, cut to `MAX_SLUG_LEN`. Raises `SlugRefused` when
    nothing slug-worthy is left (a name with no ASCII letters or digits): the person types one. It does NOT check
    the rules; `check_slug` does, on what the person confirms."""
    if not isinstance(source, str):
        raise SlugRefused(f"a name must be text, not {type(source).__name__}")
    text = source.strip()
    if "@" in text:
        text = text.split("@", 1)[0].split("+", 1)[0]
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")[:MAX_SLUG_LEN].rstrip("-")
    if not slug:
        raise SlugRefused(f"nothing in {source!r} can make a folder name (ASCII letters and digits); type one")
    return slug


def check_slug(slug: Any, taken: Iterable[str] = ()) -> str:
    """The slug itself when every rule holds, else `SlugRefused`. `taken` is the slugs under the parent now."""
    if not isinstance(slug, str):
        raise SlugRefused(f"a folder name must be text, not {type(slug).__name__}")
    if not slug:
        raise SlugRefused("the folder name is empty")
    if len(slug) > MAX_SLUG_LEN:
        raise SlugRefused(f"{slug[:12]!r}... is {len(slug)} characters; a folder name is at most {MAX_SLUG_LEN}")
    if len(slug) < MIN_SLUG_LEN:
        raise SlugRefused(f"{slug!r} is too short; a folder name is at least {MIN_SLUG_LEN} characters")
    if slug.startswith("-") or slug.endswith("-"):
        raise SlugRefused(f"{slug!r} starts or ends with a hyphen")
    if not _SLUG_RE.fullmatch(slug):
        raise SlugRefused(f"{slug!r}: a folder name is lowercase ASCII letters, digits and hyphens only")
    if slug.isdigit():
        raise SlugRefused(f"{slug!r} is all digits, which reads as a channel in a metarium:// link")
    if slug in _reserved_names():
        raise SlugRefused(f"{slug!r} is reserved and cannot be a person's folder")
    if _look_alike_of_reserved(slug):
        raise SlugRefused(f"{slug!r} looks like a reserved name and cannot be a person's folder")
    taken = set(taken)
    if slug in taken:
        raise SlugRefused(f"{slug!r} is already a folder under {PARENT_ROOT}/; pick another or take a suffixed one")
    if _look_alike_of_taken(slug, taken):
        raise SlugRefused(f"{slug!r} looks like a folder already under {PARENT_ROOT}/; pick another")
    return slug


def propose_slug(source: Any, taken: Iterable[str] = ()) -> str:
    """The slug the chat proposes for `source`: the derived one, or on a collision the first free `<base>-2`,
    `<base>-3`... Every candidate passes `check_slug` (a reserved or look-alike base is refused, never worked
    around with a suffix). Never overwrites; the person still confirms."""
    taken = set(taken)
    base = derive_slug(source)
    check_slug(base)                    # every rule but uniqueness: a refused base is never worked around with a suffix
    try:
        return check_slug(base, taken)
    except SlugRefused:
        pass                            # taken, or a look-alike of a sibling: the base passed every other rule
    for n in range(2, MAX_SUFFIX + 1):
        suffix = f"-{n}"
        cand = base[:MAX_SLUG_LEN - len(suffix)].rstrip("-") + suffix
        if cand not in taken:
            try:
                return check_slug(cand, taken)
            except SlugRefused:
                continue                # a look-alike of a sibling: try the next number
    raise SlugRefused(f"{base!r} and its numbered forms up to {MAX_SUFFIX} are taken; pick another name")


def check_archive(archive: Any) -> str:
    """The archive segment of `parann/<archive>/`: a valid, non-digit namespace segment."""
    from .standing_rules import namespace_segments  # noqa: PLC0415
    if not isinstance(archive, str):
        raise SlugRefused(f"the archive name must be text, not {type(archive).__name__}")
    if "/" in archive:
        raise SlugRefused(f"the archive name is one word, not a path ({archive[:30]!r} has a slash)")
    try:
        (seg,) = namespace_segments("/" + archive, "archive")
    except ValueError as exc:
        raise SlugRefused(str(exc)) from exc
    return seg


def parent_path(archive: Any) -> str:
    """`/parann/<archive>`: the parent every person's folder is created under (made at setup, N1)."""
    return f"/{PARENT_ROOT}/{check_archive(archive)}"


def person_namespace_path(archive: Any, slug: Any, taken: Iterable[str] = ()) -> str:
    """`/parann/<archive>/<slug>` after every slug rule and the namespace validators. The leading slash is the
    registration form (`validate_namespace_path`); the chat shows it without (`display_path`)."""
    from .app_registry import validate_namespace_path  # noqa: PLC0415
    from .standing_rules import namespace_segments  # noqa: PLC0415
    path = f"{parent_path(archive)}/{check_slug(slug, taken)}"
    try:
        validate_namespace_path(path)
        namespace_segments(path, "person namespace")
    except ValueError as exc:
        raise SlugRefused(str(exc)) from exc
    return path


def display_path(archive: Any, slug: Any) -> str:
    """`parann/<archive>/<slug>/` as the person reads it (§3A.3)."""
    return person_namespace_path(archive, slug)[1:] + "/"


def confirmation_text(archive: Any, slug: Any, taken: Iterable[str] = ()) -> str:
    """The sentence shown in the chat BEFORE anything is filed (§3A.3). Refuses (so shows nothing) for a slug the
    rules refuse: a refused slug is never offered for a yes."""
    path = person_namespace_path(archive, slug, taken)[1:] + "/"
    return f"Your folder will be **{path}**. A name cannot be changed later. OK?"


def rename_plan(archive: Any, old_slug: Any, new_slug: Any, taken: Iterable[str] = ()) -> dict:
    """A rename is a NEW namespace and a NEW seat; the old namespace stays, read-only, and nothing is moved
    (§3A.3). A plan to file through the person's console click, never an edit. Refuses a new slug equal to the old
    one, and every slug rule on the new one (`taken` lists the siblings; the old slug is added, since its namespace stays)."""
    # The OLD folder exists already: it may predate these rules (a 1-character slug) or its name may have become
    # reserved since. Only the namespace validators apply to it; the slug rules apply to the NEW one.
    from .app_registry import validate_namespace_path  # noqa: PLC0415
    from .standing_rules import namespace_segments  # noqa: PLC0415
    if not isinstance(old_slug, str) or "/" in old_slug:
        raise SlugRefused(f"the current folder name {old_slug!r} must be one segment, not a path")
    old = f"{parent_path(archive)}/{old_slug}"
    try:
        validate_namespace_path(old)
        namespace_segments(old, "current namespace")
    except ValueError as exc:
        raise SlugRefused(str(exc)) from exc
    if new_slug == old_slug:
        raise SlugRefused(f"{new_slug!r} is the current folder name; a rename needs a different one")
    new = person_namespace_path(archive, new_slug, set(taken) | {old_slug})   # the old namespace stays, so it is taken
    return {"create_namespace": new, "seat": {"namespace": new, "kind": "actant"},
            "old": {"namespace": old, "access": "read-only", "kept": True},
            "moves": False, "in_place": False}


__all__ = ["MAX_SLUG_LEN", "MIN_SLUG_LEN", "PARENT_ROOT", "RESERVED_SLUGS", "SlugRefused", "check_archive",
           "check_slug", "confirmation_text", "derive_slug", "display_path", "parent_path", "person_namespace_path",
           "propose_slug", "rename_plan"]
