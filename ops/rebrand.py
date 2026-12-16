#!/usr/bin/env python3
"""The rename executor + verifier — the residual code-identifier half of a rebrand
(docs/domain-and-branding-design.md §3). Stdlib only; NO chain, NO DNS.

Most rebrands are a DISPLAY-NAME or HOST change → edit the `product` / `domain_mapping` record (ONE
place — that's what Part 2's decoupling is FOR; see the `mnem-rebrand` skill). This tool is for the
RESIDUAL: an internal code/skill/doc SYMBOL that still carries the old token (like the past
`stream → live` rename of the actual identifier). It does a WORD-BOUNDARY-aware verified sweep and then
runs the **assert-no-stragglers gate** — the rename is not "done" until a re-grep finds ZERO survivors
of the old token in scope, EXCEPT lines carrying a `# rebrand-ok` marker (historical/changelog refs).
That gate is the exact allowlist-marker discipline of `ops/check-skill-names.sh`, applied to renames.

  ops/rebrand.py check --old <TOKEN> --new <TOKEN> [--scope code|skills|docs|all]
      DRY RUN — grep every occurrence of <old> across the scope, grouped by file + category
      (code / skills / docs / config). Prints counts. Touches nothing.

  ops/rebrand.py apply --old <TOKEN> --new <TOKEN> [--scope ...] [--substring] [--exclude <glob>]
      Rename <old>→<new> across the scope (WORD-BOUNDARY by default, so `stream` does NOT clobber
      `streamer`; pass --substring to rename inside words too), then RUN the assert-no-stragglers gate:
      re-grep <old> in scope → exit NON-ZERO listing any survivors (except `# rebrand-ok` lines).
      Prints changed files + a green/red verdict.

Scope: code = services/**, ops/**;  skills = skills/**;  docs = docs/**, *.md (repo root);
       all = the union.  Never touches .git, .venv, node_modules, or vendor/** (fork territory)
       unless --include-vendor. It renames CODE/SKILL/DOC TEXT only — it does NOT touch on-chain
       records or DNS; the skill directs THOSE to registry edits (a mainnet host is frozen).
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import re
import sys
from collections import defaultdict

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)

# The allowlist marker — a line carrying it is a DELIBERATE keep (a historical/changelog reference to the
# old name), so the assert-no-stragglers gate ignores it. Same discipline as check-skill-names.sh's
# `skill-hygiene-ok`. It is ALSO skipped by `apply` (a deliberate keep is never rewritten).
OK_MARKER = "rebrand-ok"

# Directories never walked (build/vcs/deps); vendor is fork territory — only with --include-vendor.
_ALWAYS_PRUNE = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
                 "dist", "build", ".egg-info"}
_VENDOR_PRUNE = {"vendor"}

# Scope → the roots (relative to repo root) it covers. `docs` also picks up top-level *.md.
_SCOPES = {
    "code": ["services", "ops"],
    "skills": ["skills"],
    "docs": ["docs"],
}

# Category for grouping a hit by its path (purely for the human-readable report).
_CONFIG_SUFFIXES = (".toml", ".ini", ".cfg", ".json", ".yaml", ".yml", ".env", ".conf")
_DOC_SUFFIXES = (".md", ".rst", ".txt")


def _categorize(rel: str) -> str:
    if rel.endswith(_DOC_SUFFIXES):
        return "docs"
    if rel.endswith(_CONFIG_SUFFIXES):
        return "config"
    if rel.startswith("skills" + os.sep) or rel == "skills":
        return "skills"
    return "code"


def _roots_for(scope: str) -> list[str]:
    if scope == "all":
        seen: list[str] = []
        for s in ("code", "skills", "docs"):
            for r in _SCOPES[s]:
                if r not in seen:
                    seen.append(r)
        return seen
    if scope not in _SCOPES:
        raise ValueError(f"scope={scope!r} not in {sorted(_SCOPES) + ['all']}")
    return list(_SCOPES[scope])


def _iter_files(root_dir: str, scope: str, *, include_vendor: bool, exclude: list[str]):
    """Yield (abs_path, rel_path) for every non-binary file in scope under root_dir. `docs` and `all`
    additionally yield top-level *.md at the repo root (READMEs, design docs living outside docs/)."""
    prune = set(_ALWAYS_PRUNE) if include_vendor else (_ALWAYS_PRUNE | _VENDOR_PRUNE)
    roots = _roots_for(scope)
    for r in roots:
        base = os.path.join(root_dir, r)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames
                           if d not in prune and not d.endswith(".egg-info")]
            for fn in filenames:
                ap = os.path.join(dirpath, fn)
                rel = os.path.relpath(ap, root_dir)
                if any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(fn, g) for g in exclude):
                    continue
                yield ap, rel
    # top-level *.md at the repo root (only for docs / all — a doc surface outside docs/)
    if scope in ("docs", "all"):
        for fn in sorted(os.listdir(root_dir)):
            if fn.endswith(".md"):
                ap = os.path.join(root_dir, fn)
                if os.path.isfile(ap) and not any(fnmatch.fnmatch(fn, g) for g in exclude):
                    yield ap, fn


def _pattern(old: str, *, substring: bool) -> re.Pattern:
    """The match pattern. Default is IDENTIFIER (word-boundary) mode: `\bold\b`, so `stream` never
    clobbers `streamer`/`upstream`. `--substring` matches inside words too (the deliberate opt-in)."""
    esc = re.escape(old)
    return re.compile(esc if substring else rf"\b{esc}\b")


def _live_matches(pat: re.Pattern, line: str, new: str | None) -> list[re.Match]:
    """Matches of `pat` in `line` that are NOT already part of an occurrence of the NEW token.

    Load-bearing for a PREFIXING rename — the common shape where the new name CONTAINS the old one
    (`kilai` → `mnem-kilai`, `stream` → `livestream`). `\\bkilai\\b` matches inside `mnem-kilai` (the
    `-` is a word boundary), so without this mask:
      · `apply` is NOT idempotent — a second run produces `mnem-mnem-kilai`; and
      · the assert-no-stragglers gate reports every CORRECTLY renamed line as a straggler, so the gate
        can never go green and the marker discipline gets blamed for a tool bug.
    A match wholly inside a `new` span is the finished rename, not a survivor."""
    ms = list(pat.finditer(line))
    if not ms or not new:
        return ms
    spans = [m.span() for m in re.finditer(re.escape(new), line)]
    if not spans:
        return ms
    return [m for m in ms
            if not any(s <= m.start() and m.end() <= e for s, e in spans)]


def _read_text(ap: str):
    """The file's text, or None if it is binary/undecodable (skipped — a rename touches text only)."""
    try:
        with open(ap, "r", encoding="utf-8") as f:
            return f.read()
    except (UnicodeDecodeError, OSError):
        return None


def find_occurrences(root_dir: str, old: str, scope: str, *, substring: bool,
                     include_vendor: bool = False, exclude: list[str] | None = None,
                     skip_marked: bool = False, new: str | None = None) -> dict:
    """Every occurrence of `old` in scope, as {rel_path: [(lineno, line_text), ...]}. If `skip_marked`,
    lines carrying the `# rebrand-ok` allowlist marker are EXCLUDED — that is exactly the survivor set the
    assert-no-stragglers gate cares about (a deliberate keep is not a straggler). If `new` is given, a
    match that is already part of an occurrence of `new` does NOT count (see `_live_matches`) — required
    for a PREFIXING rename like `kilai` → `mnem-kilai`, where the old token is a substring of the new."""
    pat = _pattern(old, substring=substring)
    exclude = exclude or []
    out: dict = {}
    for ap, rel in _iter_files(root_dir, scope, include_vendor=include_vendor, exclude=exclude):
        text = _read_text(ap)
        if text is None:
            continue
        hits = []
        for i, line in enumerate(text.splitlines(), start=1):
            if _live_matches(pat, line, new):
                if skip_marked and OK_MARKER in line:
                    continue
                hits.append((i, line.rstrip("\n")))
        if hits:
            out[rel] = hits
    return out


def check(root_dir: str, old: str, new: str, scope: str, *, substring: bool,
          include_vendor: bool = False, exclude: list[str] | None = None,
          stream=sys.stdout) -> int:
    """DRY RUN: report every occurrence of `old` in scope, grouped by file + category, with counts.
    Returns 0 always (a dry run never fails). `new` is shown so the operator sees the intended rename."""
    occ = find_occurrences(root_dir, old, scope, substring=substring,
                           include_vendor=include_vendor, exclude=exclude, new=new)
    mode = "substring" if substring else "identifier (word-boundary)"
    total = sum(len(v) for v in occ.values())
    print(f"rebrand check: {old!r} → {new!r}  ·  scope={scope}  ·  mode={mode}", file=stream)
    if not occ:
        print(f"  no occurrences of {old!r} in scope — nothing to rename.", file=stream)
        return 0
    by_cat: dict = defaultdict(lambda: [0, 0])   # category -> [files, hits]
    for rel in sorted(occ):
        hits = occ[rel]
        cat = _categorize(rel)
        by_cat[cat][0] += 1
        by_cat[cat][1] += len(hits)
        print(f"  [{cat}] {rel}  ({len(hits)})", file=stream)
        for lineno, line in hits:
            marked = f"   <- {OK_MARKER}" if OK_MARKER in line else ""
            print(f"      {lineno}: {line.strip()[:100]}{marked}", file=stream)
    print("  ---", file=stream)
    for cat in sorted(by_cat):
        files, hits = by_cat[cat]
        print(f"  {cat}: {hits} occurrence(s) in {files} file(s)", file=stream)
    print(f"  TOTAL: {total} occurrence(s) in {len(occ)} file(s)", file=stream)
    return 0


def _rewrite_file(ap: str, pat: re.Pattern, new: str) -> int:
    """Rewrite `pat`→`new` in the file, SKIPPING any line carrying the `# rebrand-ok` marker (a deliberate
    keep is never rewritten) and any match that is ALREADY part of an occurrence of `new` (so a prefixing
    rename is IDEMPOTENT — `kilai`→`mnem-kilai` twice does not yield `mnem-mnem-kilai`). Returns the number
    of lines changed; writes only if >0."""
    text = _read_text(ap)
    if text is None:
        return 0
    lines = text.splitlines(keepends=True)
    changed = 0
    for i, line in enumerate(lines):
        if OK_MARKER in line:
            continue
        ms = _live_matches(pat, line, new)
        if not ms:
            continue
        newline = line
        for m in reversed(ms):                       # right-to-left keeps earlier spans valid
            newline = newline[:m.start()] + new + newline[m.end():]
        if newline != line:
            lines[i] = newline
            changed += 1
    if changed:
        with open(ap, "w", encoding="utf-8") as f:
            f.write("".join(lines))
    return changed


def assert_no_stragglers(root_dir: str, old: str, scope: str, *, substring: bool,
                         include_vendor: bool = False, exclude: list[str] | None = None,
                         stream=sys.stdout, new: str | None = None) -> int:
    """THE gate — the load-bearing verifier. Re-grep `old` in scope AFTER a rename; a survivor NOT
    carrying the `# rebrand-ok` marker means the rename is incomplete → return 1 (non-zero), listing each
    straggler (file:line). Zero survivors → return 0 (green). Same allowlist-marker discipline as
    check-skill-names.sh. A pure function of the tree, so it is unit-testable in isolation and reusable as
    a standalone assertion (`apply` calls it; a CI step could too)."""
    survivors = find_occurrences(root_dir, old, scope, substring=substring,
                                 include_vendor=include_vendor, exclude=exclude, skip_marked=True,
                                 new=new)
    if not survivors:
        print(f"✓ assert-no-stragglers: no un-marked occurrence of {old!r} remains in scope={scope}",
              file=stream)
        return 0
    print(f"✗ assert-no-stragglers: {sum(len(v) for v in survivors.values())} survivor(s) of {old!r} "
          f"in scope={scope} — the rename is INCOMPLETE:", file=stream)
    for rel in sorted(survivors):
        for lineno, line in survivors[rel]:
            print(f"    {rel}:{lineno}: {line.strip()[:100]}", file=stream)
    print(f"  — rename each, OR append '# {OK_MARKER}' to a line that is a deliberate historical keep.",
          file=stream)
    return 1


def apply(root_dir: str, old: str, new: str, scope: str, *, substring: bool,
          include_vendor: bool = False, exclude: list[str] | None = None,
          stream=sys.stdout) -> int:
    """Perform the rename `old`→`new` across scope (word-boundary unless `substring`), skipping
    `# rebrand-ok` lines, then RUN the assert-no-stragglers gate. Prints the changed files and a
    green/red verdict. Returns the gate's exit code (0 iff no straggler remains)."""
    if not old or not new:
        raise ValueError("apply needs a non-empty --old and --new")
    pat = _pattern(old, substring=substring)
    exclude = exclude or []
    changed_files: list[tuple[str, int]] = []
    for ap, rel in _iter_files(root_dir, scope, include_vendor=include_vendor, exclude=exclude):
        n = _rewrite_file(ap, pat, new)
        if n:
            changed_files.append((rel, n))
    mode = "substring" if substring else "identifier (word-boundary)"
    print(f"rebrand apply: {old!r} → {new!r}  ·  scope={scope}  ·  mode={mode}", file=stream)
    if not changed_files:
        print(f"  no files changed (no occurrence of {old!r} outside marked lines).", file=stream)
    else:
        for rel, n in sorted(changed_files):
            print(f"  renamed {rel}  ({n} line(s))", file=stream)
        print(f"  --- {sum(n for _, n in changed_files)} line(s) across "
              f"{len(changed_files)} file(s)", file=stream)
    # the gate — the rename is not "done" until this is green.
    return assert_no_stragglers(root_dir, old, scope, substring=substring,
                                include_vendor=include_vendor, exclude=exclude, stream=stream, new=new)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rebrand.py",
        description="Verified code/skill/doc rename with an assert-no-stragglers gate (§3). NOT chain/DNS.")
    ap.add_argument("--root", default=_ROOT,
                    help="repo root to operate on (default: this repo). Tests pass a fixture dir.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, help_ in (("check", "DRY RUN — list occurrences of --old, grouped + counted."),
                        ("apply", "rename --old→--new, then run the assert-no-stragglers gate.")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--old", required=True, help="the token being renamed FROM.")
        p.add_argument("--new", required=True, help="the token being renamed TO.")
        p.add_argument("--scope", default="all", choices=["code", "skills", "docs", "all"],
                       help="code=services,ops · skills=skills · docs=docs,*.md · all=union (default).")
        p.add_argument("--substring", action="store_true",
                       help="match inside words too (default: word-boundary, so `stream`≠`streamer`).")
        p.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                       help="skip paths matching this glob (repeatable).")
        p.add_argument("--include-vendor", action="store_true",
                       help="also walk vendor/** (fork territory — off by default).")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    kw = dict(substring=args.substring, include_vendor=args.include_vendor, exclude=args.exclude)
    if args.cmd == "check":
        return check(args.root, args.old, args.new, args.scope, **kw)
    return apply(args.root, args.old, args.new, args.scope, **kw)


if __name__ == "__main__":
    raise SystemExit(main())
