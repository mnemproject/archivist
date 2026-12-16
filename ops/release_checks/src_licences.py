"""src.licences: every third_party licence is on the redistribution allowlist.

Reads each LICENSE*/COPYING*/NOTICE* under third_party/ at the commit, classifies it by kind from its text, and
fails on a kind that is not in ops/release-checklist-licences.json, on a licence that forbids redistribution, on
an unrecognised licence, and on a vendored unit that carries no licence file at all. A "unit" is a top-level
third_party directory, except under third_party/anthropic-skills/skills/ where each skill is its own unit (each
skill there has its own licence terms). NOTICE files are attribution, not a licence: reported, never classified.
Evidence: counts per kind and `path kind` for each failure, never licence text."""
import json
import re

from release_checks import gitfiles
from release_checks.core import error, fail, ok

ALLOWLIST = "ops/release-checklist-licences.json"
# a name that STARTS with the word is a licence file whatever its extension (`COPYING.GPL`, `LICENSE.GPLv3`,
# `COPYING.LIB`, `LICENSE-GPL.html`); the word anywhere in the name (`ArsenalSC-OFL.txt`) counts only for a text
# extension; anything under a LICENSES/ folder (REUSE layout) is a licence file
LICENCE_START = re.compile(r"^(ofl|licen[sc]e|copying|unlicense)", re.I)
LICENCE_NAME = re.compile(r"(^|[-_.])(ofl|licen[sc]e|copying|unlicense)([-_.]|$)", re.I)
LICENCE_EXT = (".txt", ".md", ".rst", "")
# a "may not be redistributed" shape that the OFL's own text does not contain (checked against the repo's 27 real
# OFL files): it wins over `ofl`. "All rights reserved" alone does NOT: real OFL fonts carry it in their copyright line.
_MODAL = (r"(?:may not|must not|shall not|cannot|can not|do not|don't|not be|not permitted to|not allowed to|"
          r"no right to|prohibited from|forbidden to)")
# the plain verb "distribute" after a modal is only taken from the "you may not ..." family, close by: the OFL itself
# says "must not be distributed under any other license" and Apache says "do not pertain ... its distribution"
_PERSONAL = (r"(?:may not|must not|shall not|cannot|can not|do not|don't|not permitted to|not allowed to|no right to|"
             r"prohibited from|forbidden to)")
_NO_REDIST = re.compile(_MODAL + r"\W.{0,120}?redistribut"
                        r"|" + _PERSONAL + r"\W.{0,40}?\bdistribut(?:e|ing)\b"
                        r"|(?:re)?distribut\w*\s.{0,40}?(?:prohibited|forbidden|not permitted|not allowed)"
                        r"|no (?:re)?distribution(?: is)? (?:allowed|permitted)|not for (?:re)?distribution")
NOTICE_NAME = re.compile(r"^notice([._-].*)?$", re.I)

# (kind, test over the normalised text). Order matters: forbidden shapes first, so a file that says both
# "Apache" and "may not be redistributed" is not waved through.
_KINDS = (
    ("agpl", lambda t: "gnu affero general public license" in t),
    ("lgpl", lambda t: "gnu lesser general public license" in t),
    ("gpl", lambda t: "gnu general public license" in t),
    # after the copyleft kinds (a file that is also GPL is forbidden), before the "no redistribution" heuristic:
    # the OFL's own text says things like "may not be used" that the heuristic would misread
    ("ofl", lambda t: "sil open font license" in t and not _NO_REDIST.search(t)),
    ("proprietary-no-redistribution", lambda t: bool(_NO_REDIST.search(t)) or bool(re.search(
        r"(may not|not be|no right to|prohibited from|shall not).{0,40}(redistribut|distribut|copy|sublicen)", t))
        or "all rights reserved" in t and "permission is hereby granted" not in t and "apache" not in t
        and "redistribution and use in source" not in t),
    ("apache-2.0", lambda t: "apache license" in t and "version 2.0" in t),
    ("mit", lambda t: "permission is hereby granted, free of charge" in t),
    ("bsd-3-clause", lambda t: "redistribution and use in source and binary forms" in t
        and "neither the name" in t),
    ("bsd-2-clause", lambda t: "redistribution and use in source and binary forms" in t),
    ("isc", lambda t: "permission to use, copy, modify, and/or distribute this software for any purpose" in t),
    ("unlicense", lambda t: "this is free and unencumbered software released into the public domain" in t),
    ("cc0-1.0", lambda t: "cc0 1.0 universal" in t),
)


def classify(text):
    t = re.sub(r"\s+", " ", text.lower())
    for kind, test in _KINDS:
        if test(t):
            return kind
    return "unknown"


def unit_of(path):
    """The vendored unit a third_party file belongs to, or None for a loose file that is not part of one (an index
    or a note at the top of third_party/ or of a vendoring folder). A unit is a top-level third_party directory;
    under third_party/anthropic-skills/ each skill (skills/<name>) and each other folder (spec/, template/) is its
    own unit, since each carries its own terms."""
    parts = path.split("/")
    if len(parts) <= 2:
        return None
    if parts[1] == "anthropic-skills":
        if parts[2] == "skills":
            return "/".join(parts[:4]) if len(parts) >= 5 else None
        return "/".join(parts[:3]) if len(parts) >= 4 else None
    return "/".join(parts[:2])


def is_licence_file(path):
    parts = path.split("/")
    base = parts[-1]
    if any(p.lower() in ("licenses", "licences") for p in parts[:-1]):
        return True
    if LICENCE_START.match(base):
        return True
    ext = "." + base.rsplit(".", 1)[1].lower() if "." in base else ""
    return bool(LICENCE_NAME.search(base)) and ext in LICENCE_EXT


def run(ctx):
    try:
        # the allowlist is read FROM THE COMMIT, never the working tree: an edit that is not in the commit cannot
        # make the commit pass
        conf = json.loads(gitfiles.read_text(ctx.root, ctx.commit, ALLOWLIST) or "")
        allowed, forbidden = set(conf["allowed_kinds"]), set(conf["forbidden_kinds"])
    except (gitfiles.GitError, ValueError, KeyError, TypeError):
        return error("the licence allowlist %s is missing or unreadable at this commit" % ALLOWLIST)
    try:
        files = gitfiles.list_files(ctx.root, ctx.commit, "third_party")
        units = {}
        for p in files:
            if unit_of(p) is not None:
                units.setdefault(unit_of(p), [])
        counts, problems, notices = {}, [], 0
        for p in files:
            base = p.rsplit("/", 1)[-1]
            if NOTICE_NAME.match(base):
                notices += 1
                continue
            if not is_licence_file(p):
                continue
            text = gitfiles.read_text(ctx.root, ctx.commit, p)
            kind = "unreadable" if text is None else classify(text)
            counts[kind] = counts.get(kind, 0) + 1
            if unit_of(p) is not None:
                units[unit_of(p)].append(kind)
            if kind in forbidden:
                problems.append("%s %s (forbids redistribution or copyleft)" % (p, kind))
            elif kind == "unknown" and unit_of(p) is None:
                pass  # a loose index or note at the top of third_party that is not a licence text: not a problem
            elif kind not in allowed:
                problems.append("%s %s (not on the allowlist)" % (p, kind))
    except gitfiles.GitError as e:
        return error(str(e))
    if not files:
        return error("no third_party files at this commit; nothing was checked")
    for unit, kinds in sorted(units.items()):
        if not kinds:
            problems.append("%s has no licence file" % unit)
    summary = "%d licence files in %d units (%s), %d notices; file list from git ls-tree, not ship.py" % (
        sum(counts.values()), len(units), ", ".join("%s %d" % kv for kv in sorted(counts.items())) or "none",
        notices)
    if problems:
        return fail("%d problems: %s. %s" % (len(problems), "; ".join(problems), summary))
    return ok(summary)
