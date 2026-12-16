"""`non_distributable` — the FIRST code that reads the marker the archivist's intake writes.

The mnem-archivist skill (§3, §6) files every externally-sourced item into ONE folder with its media, its
companions, a `<slug>.license.md` and an `archive_process_report` yObj; an item kept only for personal
reference is marked `"non_distributable": true` in that report and its `.license.md` says so in words. The
skill states the contract — such an item may not be "served, published, or exposed through any endpoint" —
and states the honest limit: until now, no serving component read the marker. This module is the reader.
Anything that hands bytes to someone who is not the book's own reader (the drive's read links first; the
Reading Room's public mirror and any permalink later) asks it before serving.

THE RULE IS CONSERVATIVE BY CONSTRUCTION: when the folder's own records cannot say which files an item's
marker covers, every file in the folder is withheld. A false refusal costs a share that has to be made
another way; a false admission is the one thing the marker exists to prevent.

Per folder (an item's files never span folders — the skill's §6 settled layout):

1. The reports are the `archive_process_report` yObjs in the folder. A report another report in the folder
   `supersedes` is history, not the present; it is ignored.
2. A present report with `non_distributable` truthy withholds: every name in its `companions` (strings or
   lists), the basename of `store_path.path`, every name that starts with the item's SLUG + "." (the media's
   basename without its extension), and the report's own leaf. A marked report that names nothing
   (no companions, no store path) withholds the WHOLE folder.
3. A `<slug>.license.md` whose text declares the item non-distributable withholds `<slug>.*` even with no
   report beside it (a report lost or never filed must not open the door the licence closed).
4. Any OTHER record (not a report — reports are judged by rules 1–2) whose own top-level
   `non_distributable` is truthy is withheld.

Names compare with a trailing `.yobj` removed, so a source-bearing record `talk.mp4.yobj` is the `talk.mp4`
a report names.

PURE: the caller lists the folder and hands over the parsed reports and the licence texts.
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping, Optional

REPORT_YTYPE = "/ytypes/archive_process_report/"
_LICENSE_SUFFIX = ".license.md"
_MARK_RE = re.compile(r"non[\s_-]?distributable", re.IGNORECASE)


def _base(name: str) -> str:
    name = str(name or "").rsplit("/", 1)[-1]
    return name[:-5] if name.endswith(".yobj") else name


def _names_in(value) -> list:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str)]
    if isinstance(value, Mapping):
        out: list = []
        for v in value.values():
            out.extend(_names_in(v))
        return out
    return []


def _slug_of(name: str) -> Optional[str]:
    base = _base(name)
    if "." not in base:
        return base or None
    return base.rsplit(".", 1)[0] or None


def license_marks(text: str) -> bool:
    """Does a `.license.md` declare its item non-distributable? Any mention of the marker counts — the
    licence of a distributable item has no reason to name it, and a false positive only withholds."""
    return bool(_MARK_RE.search(text or ""))


def withheld(names: Iterable[str], records: Mapping[str, dict],
             license_texts: Optional[Mapping[str, str]] = None) -> set:
    """The subset of `names` (the folder's leaf names, basenames) that must not be served.

    `records` maps a leaf name to its parsed yObj, for every `.yobj` leaf in the folder the caller could
    read (reports and source-bearing records alike); `license_texts` maps a `*.license.md` leaf name to its
    text. A `.yobj` the caller could not parse should simply be absent — it withholds nothing by itself, and
    the media it would have described is still withheld by its licence or by a sibling report."""
    names = [str(n) for n in names]
    licence = dict(license_texts or {})
    refused: set = set()
    slugs: set = set()
    whole_folder = False

    reports = {n: r for n, r in records.items() if isinstance(r, Mapping) and r.get("ytype") == REPORT_YTYPE}
    superseded = {str(r.get("supersedes")) for r in reports.values() if r.get("supersedes")}
    for leaf, rep in reports.items():
        if str(rep.get("uuid")) in superseded:
            continue
        if not rep.get("non_distributable"):
            continue
        refused.add(_base(leaf))
        named = [_base(n) for n in _names_in(rep.get("companions"))]
        store = (rep.get("store_path") or {}).get("path") if isinstance(rep.get("store_path"), Mapping) else None
        if isinstance(store, str) and store:
            named.append(_base(store))
        if not named:
            whole_folder = True
            continue
        refused.update(named)
        media = (rep.get("companions") or {}).get("media") if isinstance(rep.get("companions"), Mapping) else None
        for n in ([media] if isinstance(media, str) else []) + ([store] if isinstance(store, str) else []):
            slug = _slug_of(n)
            if slug:
                slugs.add(slug)

    for leaf, rec in records.items():
        if isinstance(rec, Mapping) and rec.get("ytype") != REPORT_YTYPE and rec.get("non_distributable"):
            refused.add(_base(leaf))

    for leaf, text in licence.items():
        if leaf.endswith(_LICENSE_SUFFIX) and license_marks(text):
            slugs.add(_base(leaf)[: -len(_LICENSE_SUFFIX)])

    if whole_folder:
        return set(names)
    out = set()
    for n in names:
        b = _base(n)
        if b in refused or any(b == s or b.startswith(s + ".") for s in slugs):
            out.add(n)
    return out


def is_distributable(name: str, names: Iterable[str], records: Mapping[str, dict],
                     license_texts: Optional[Mapping[str, str]] = None) -> bool:
    """One leaf's answer, judged in its folder's context (`withheld`)."""
    all_names = list(names)
    if name not in all_names:
        all_names.append(name)
    return name not in withheld(all_names, records, license_texts)
