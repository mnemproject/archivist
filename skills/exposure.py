#!/usr/bin/env python3
"""Skill EXPOSURE — the single source of truth for where each skill may run.

Every skill declares `expose: operator | custodian` in its SKILL.md frontmatter:

  operator   — ships everywhere: the studio DIST, an operator OR custodian cloud
               session, and Claude Code. Content-plane / data-modelling skills.
  custodian  — TRUSTED runtimes only (Claude Code on a trusted box, the custodian
               cloud session). NEVER bundled into a shipped dist. The "arann secret   # rebrand-ok: the app, not the skill
               sauce": governance, infra, chain, sudo, devops, recovery.

Roles are cumulative: an operator cloud session loads `operator`; a custodian cloud
session loads `operator ∪ custodian` (a custodian is an operator first).

SAFE DEFAULT: anything not explicitly `operator` is `custodian` — you never leak the
secret sauce by omission; promoting a skill to `operator` later is the easy direction.

Commands:
  exposure.py apply     # write `expose:` frontmatter into every SKILL.md (idempotent)
  exposure.py check     # assert every skill has a valid tier; print the manifest
  exposure.py bundle operator   # list the skills a studio dist / operator session ships
  exposure.py guard operator <name...>   # exit 1 if any named skill is NOT operator
                                         # (the dist guard: run over what a build bundles)
  exposure.py bundle arann      # the skills a person running their OWN mnem (arann) installs

THE ARANN SET is an INSTALL set, not a tier: what someone running their own archive on their own machine
(docs/arann-local-plan.md §4.3) needs to run, use and keep it. They are their own custodian, so it holds
custodian-tier skills too; it is for a trusted box (their own), never for a shipped dist. `check` fails if
a name in it is not a skill here. `ops/install-skills.sh --arann` installs only this set.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# The ONLY hand-maintained list: skills that ship to operators. Everything else is
# custodian by the safe default. Keep this alphabetical.
OPERATOR = {
    "messenger",                  # sealed messaging
    "mnem-app-data-modeling",     # design an app's data model
    "mnem-application-creator",   # build a new app
    "mnem-application-installer", # install an app instance
    "mnem-archivist",             # intake judgement: licence gate + path/shard choice + the report
    "mnem-archivist-file",        # day-to-day file/retrieve (the archiving actant)
    "mnem-blog",                  # write a blog post from the archive; drafts versioned in a databook
    "mnem-chain-report",          # a 60-second narrated chain-health video; read-only, config-driven
    "mnem-correspondence",        # operator ⇄ custodian correspondence (operator side)
    "mnem-graph-review",          # the graph review round between stage and push (every intake)
    "mnem-kilai",                 # git-over-books worktree (the uniform book layer)
    "mnem-kodi",                  # timelines app
    "mnem-post-office",           # encrypted mail
    "mnem-project",               # run a book as a project
    "mnem-storyboard",            # public maker: author a reel + push it to mnembyte
    "yettagam-software-design",   # schema design
    "yettagam-yip-submission",    # propose a YIP (contributor side)
}

VALID = ("operator", "custodian")

# The arann install set (docs/arann-local-plan.md §4.3). Hand-maintained, alphabetical within each group.
ARANN = {
    # core: run, use and keep your own archive
    "mnem-arann", "mnem-selfhost", "mnem-archivist", "mnem-archivist-file", "mnem-archivist-operator", "mnem-chain-acl",
    "mnem-correspondence", "mnem-graph-review", "mnem-kilai", "mnem-operator", "mnem-operator-recovery",
    "mnem-project", "mnem-request-loop", "mnem-troubleshooter", "mnem-update",
    # your chain
    "metarium-chain-deployment", "metarium-chain-operator", "mnem-chain-report", "mnem-chain-sleep",
    # preservation
    "mnem-accession", "mnem-custodian-decommission", "mnem-restore", "mnem-sudo-decommission",
    # schemas
    "yettagam-software-design", "yettagam-yip-submission",
    # the cloud target (moving to, or adding, your own GCP)
    "mnem-appengine-deploy", "mnem-cloudrun-deploy", "mnem-domains", "mnem-gcp-deploy",
    # building apps on your archive
    "mnem-app-data-modeling", "mnem-application-creator", "mnem-application-installer", "mnem-build-loop",
}
SETS = {"arann": ARANN}


def tier_for(name: str) -> str:
    return "operator" if name in OPERATOR else "custodian"


def skill_dirs() -> list[Path]:
    return sorted(p.parent for p in HERE.glob("*/SKILL.md"))


def _frontmatter_bounds(lines: list[str]) -> tuple[int, int] | None:
    if not lines or lines[0].rstrip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            return 0, i
    return None


def apply() -> int:
    changed = 0
    for d in skill_dirs():
        name = d.name
        f = d / "SKILL.md"
        lines = f.read_text().splitlines(keepends=True)
        b = _frontmatter_bounds(lines)
        if b is None:
            print(f"!! {name}: no frontmatter — skipped", file=sys.stderr)
            continue
        start, end = b
        fm = lines[start + 1 : end]
        # already has a top-level `expose:`?
        if any(ln.startswith("expose:") for ln in fm):
            continue
        tier = tier_for(name)
        # insert right after the top-level `name:` line (else at the top of the fm)
        insert_at = start + 1
        for i in range(start + 1, end):
            if lines[i].startswith("name:"):
                insert_at = i + 1
                break
        lines.insert(insert_at, f"expose: {tier}\n")
        f.write_text("".join(lines))
        print(f"   {name}: expose: {tier}")
        changed += 1
    print(f"\napplied to {changed} skill(s); {len(skill_dirs())} total")
    return 0


def _read_tier(d: Path) -> str | None:
    lines = d.joinpath("SKILL.md").read_text().splitlines()
    b = _frontmatter_bounds(lines)
    if b is None:
        return None
    for ln in lines[b[0] + 1 : b[1]]:
        if ln.startswith("expose:"):
            return ln.split(":", 1)[1].strip()
    return None


def check() -> int:
    ok = True
    tiers: dict[str, list[str]] = {"operator": [], "custodian": []}
    for d in skill_dirs():
        t = _read_tier(d)
        if t not in VALID:
            print(f"!! {d.name}: expose = {t!r} (must be one of {VALID})", file=sys.stderr)
            ok = False
            continue
        tiers[t].append(d.name)
    for t in VALID:
        print(f"\n{t} ({len(tiers[t])}):")
        for n in tiers[t]:
            print(f"  {n}")
    names = {d.name for d in skill_dirs()}
    for set_name, members in SETS.items():
        missing = sorted(members - names)
        if missing:
            print(f"!! the {set_name} set names skills that are not here: {', '.join(missing)}", file=sys.stderr)
            ok = False
        else:
            print(f"\n{set_name} set ({len(members)}): all present")
    if not ok:
        print("\nFAIL: some skills have no/invalid exposure tier, or a set names a missing skill", file=sys.stderr)
        return 1
    print("\nOK: every skill has a valid exposure tier")
    return 0


def bundle(tier: str) -> int:
    if tier in SETS:
        for name in sorted(SETS[tier]):
            print(name)
        return 0
    if tier not in VALID:
        print(f"tier must be one of {VALID} (or a set: {', '.join(SETS)})", file=sys.stderr)
        return 2
    for d in skill_dirs():
        if _read_tier(d) == tier:
            print(d.name)
    return 0


def guard(expected: str, names: list[str]) -> int:
    """The dist guard: assert every named skill is `expected` tier. Run over the set a
    build is about to bundle (e.g. studio → `guard operator <bundled...>`)."""
    bad = [n for n in names if tier_for(n) != expected]
    if bad:
        print(f"GUARD FAIL: not {expected}: {', '.join(bad)}", file=sys.stderr)
        return 1
    print(f"GUARD OK: all {len(names)} skill(s) are {expected}")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "apply":
        return apply()
    if cmd == "check":
        return check()
    if cmd == "bundle":
        return bundle(rest[0] if rest else "operator")
    if cmd == "guard":
        return guard(rest[0], rest[1:]) if rest else 2
    print(f"unknown command {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
