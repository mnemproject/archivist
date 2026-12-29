#!/usr/bin/env python3
"""ops/version.py — this repo's version, worked out from git (docs/versioning-and-updates-plan.md §2).

    MAJOR.MINOR.PATCH, three plain integers.
    MAJOR  the author's call: 0 until he calls it stable (`major`).
    MINOR  +1 at every nightly build, when something merged since the last one (`nightly`).
    PATCH  every merged PR on main: the first-parent commits since the last nightly tag. Derived, never written.

A nightly or major release is an ANNOTATED git tag `vM.N.0`, cut by ONE writer: the codebook nightly
(`ops/codebook-nightly.py`, which imports `notes` and `tag_message` from here) and pushed to GitHub. Its
message holds the release notes and a `breaking: true|false` line, which `ops/update.py` reads. No file in the
tree carries the version, so a PR never has to bump anything and two PRs never race on a version line.
A major is the author's call: `ops/codebook-nightly.py major NAME --yes`.

Before the first release tag exists the version is 0.0.0; the first nightly tags v0.1.0.

    ops/version.py                      print the version (e.g. 0.4.7)
    ops/version.py show --json          version, base tag, patch, commit, dirty
    ops/version.py notes                the notes the next nightly would carry
    ops/version.py stamp --out FILE     write the version JSON for a build (images have no .git)

A DOWNLOADED copy (the release zip: no `.git`) reads its version from the `RELEASE.json` the release put in it.

Stdlib only; runs on Python 3.9+.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent

#: A release tag: vM.N.0 (nightlies and majors). Tags of any other shape are ignored.
RELEASE_TAG_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.0$")
#: "Merge pull request #1067 from owner/branch" — the PR number of a merge commit.
_MERGE_PR_RE = re.compile(r"^Merge pull request #([0-9]+) from ")
#: "title (#1067)" — a squash-merged PR.
_SQUASH_PR_RE = re.compile(r"\(#([0-9]+)\)$")
#: A commit that says it breaks something: a `BREAKING:`/`BREAKING CHANGE:` line, or `type!:` in the subject.
_BREAKING_LINE_RE = re.compile(r"^\s*BREAKING(?: CHANGE)?:\s*(.+)$", re.MULTILINE)
_BANG_SUBJECT_RE = re.compile(r"^[a-z][a-z0-9_-]*(?:\([^)]*\))?!:")

DEFAULT_BRANCH = "main"


class VersionError(RuntimeError):
    """A release step refused, with the reason."""


def git(repo: Path, *args: str, check: bool = True) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and out.returncode != 0:
        raise VersionError(f"git {' '.join(args)} failed: {out.stderr.strip() or out.stdout.strip()}")
    return out.stdout.strip()


def parse(version: str) -> tuple[int, int, int]:
    m = re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version.strip())
    if not m:
        raise VersionError(f"not a version: {version!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def fmt(v: tuple[int, int, int]) -> str:
    return f"{v[0]}.{v[1]}.{v[2]}"


def release_tags(repo: Path, *, merged_into: Optional[str] = None) -> list[tuple[tuple[int, int, int], str]]:
    """Every release tag `vM.N.0`, sorted ascending by version. With `merged_into`, only tags reachable from it."""
    args = ["tag", "--list", "v*"]
    if merged_into:
        args[1:1] = ["--merged", merged_into]
    found = []
    for name in git(repo, *args).splitlines():
        m = RELEASE_TAG_RE.match(name.strip())
        if m:
            found.append(((int(m.group(1)), int(m.group(2)), 0), name.strip()))
    return sorted(found)


RELEASE_FILE = "RELEASE.json"
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def zip_release(repo: Path) -> Optional[dict]:
    """`{product, version, commit}` when `repo` is a downloaded release (no `.git` of its own, and a RELEASE.json that
    names a release), else None. The file says what the copy IS; it is no proof (the signed suite pin is)."""
    if (repo / ".git").exists():
        return None
    try:
        body = json.loads((repo / RELEASE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    product, version, commit = body.get("product"), body.get("version"), body.get("source_commit")
    if not (isinstance(product, str) and product and isinstance(version, str) and isinstance(commit, str)
            and _COMMIT_RE.match(commit)):
        return None
    try:
        return {"product": product, "version": fmt(parse(version)), "commit": commit}
    except VersionError:
        return None


def current(repo: Path = ROOT, ref: str = "HEAD") -> dict:
    """The version of `ref`: the newest release tag it contains, plus PATCH = first-parent commits since it. In a
    downloaded release (`zip_release`), the release it is: git is never asked (it would answer for a repository the
    download happens to sit in)."""
    rel = zip_release(repo) if ref == "HEAD" else None
    if rel:
        return {"version": rel["version"], "base_tag": f"v{rel['version']}", "patch": 0, "commit": rel["commit"],
                "dirty": False}
    commit = git(repo, "rev-parse", ref)
    tags = release_tags(repo, merged_into=ref)
    if tags:
        base, base_tag = tags[-1]
        patch = int(git(repo, "rev-list", "--first-parent", "--count", f"{base_tag}..{ref}"))
    else:
        base, base_tag, patch = (0, 0, 0), None, 0
    dirty = bool(git(repo, "status", "--porcelain", "--untracked-files=no")) if ref == "HEAD" else False
    return {
        "version": fmt((base[0], base[1], patch)),
        "base_tag": base_tag,
        "patch": patch,
        "commit": commit,
        "dirty": dirty,
    }


def _commits(repo: Path, since: Optional[str], ref: str) -> list[dict]:
    """First-parent commits in (since, ref], oldest first, each `{commit, subject, body}`."""
    rng = f"{since}..{ref}" if since else ref
    raw = git(repo, "log", "--first-parent", "--reverse", "--format=%H%x1f%s%x1f%b%x1e", rng)
    out = []
    for rec in raw.split("\x1e"):
        rec = rec.strip("\n")
        if not rec.strip():
            continue
        sha, subject, body = (rec.split("\x1f") + ["", ""])[:3]
        out.append({"commit": sha.strip(), "subject": subject.strip(), "body": body.strip()})
    return out


def _all_commits(repo: Path, since: Optional[str], ref: str) -> list[dict]:
    """Every commit in (since, ref], every parent followed (the PRs' own commits included)."""
    rng = f"{since}..{ref}" if since else ref
    raw = git(repo, "log", "--format=%H%x1f%s%x1f%b%x1e", rng)
    out = []
    for rec in raw.split("\x1e"):
        if rec.strip():
            sha, subject, body = (rec.strip("\n").split("\x1f") + ["", ""])[:3]
            out.append({"commit": sha.strip(), "subject": subject.strip(), "body": body.strip()})
    return out


def notes(repo: Path = ROOT, since: Optional[str] = None, ref: str = "HEAD") -> dict:
    """What changed in (since, ref]: one line per merged PR (or direct commit), and what says it breaks.

    With no `since` (the first release ever) the whole history is summarised in one line: listing thousands
    of pre-version commits helps nobody."""
    if since is None:
        total = int(git(repo, "rev-list", "--first-parent", "--count", ref))
        prs = sum(1 for c in _commits(repo, None, ref)
                  if _MERGE_PR_RE.match(c["subject"]) or _SQUASH_PR_RE.search(c["subject"]))
        return {"changes": [f"first versioned release: {prs} merged PRs and {total} commits on the main line "
                            "before it"], "breaking": []}
    lines, breaking = [], []
    for c in _commits(repo, since, ref):
        m = _MERGE_PR_RE.match(c["subject"])
        title = ((c["body"].splitlines() or [c["subject"]])[0].strip() or c["subject"]) if m else c["subject"]
        lines.append(f"#{m.group(1)} {title}" if m else title)
        if _BANG_SUBJECT_RE.match(title):
            breaking.append(lines[-1])
    # A BREAKING line can sit in any commit of a PR's branch, or in its merge message: GitHub's merge commit
    # carries only the PR title, so every commit in the range is read, not just the main line.
    for c in _all_commits(repo, since, ref):
        for b in _BREAKING_LINE_RE.findall(f"{c['subject']}\n{c['body']}"):
            if b.strip() not in breaking:
                breaking.append(b.strip())
    return {"changes": lines, "breaking": breaking}


def tag_message(product: str, version: tuple[int, int, int], kind: str, n: dict, *,
                when: Optional[datetime] = None) -> str:
    """The annotated tag's message. `ops/update.py` reads the `breaking:` line and shows the rest."""
    when = when or datetime.now(timezone.utc)
    out = [f"{product} {fmt(version)} ({kind}, {when.strftime('%Y-%m-%d')})", "",
           f"breaking: {'true' if n['breaking'] else 'false'}"]
    if n["breaking"]:
        out += ["", "Breaking:"] + [f"- {b}" for b in n["breaking"]]
    out += ["", "Changes:"] + ([f"- {c}" for c in n["changes"]] or ["- (none)"])
    return "\n".join(out) + "\n"


def _product(repo: Path) -> str:
    rel = zip_release(repo)
    if rel:
        return rel["product"]
    url = git(repo, "remote", "get-url", "origin", check=False)
    name = url.rstrip("/").rsplit("/", 1)[-1] if url else repo.name
    return name[:-4] if name.endswith(".git") else name


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, default=ROOT)
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("show")
    s.add_argument("--json", action="store_true")
    s.add_argument("--ref", default="HEAD")
    sub.add_parser("notes")
    st = sub.add_parser("stamp")
    st.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    repo = a.repo.resolve()
    try:
        if a.cmd in (None, "show"):
            cur = current(repo, getattr(a, "ref", "HEAD"))
            print(json.dumps(cur, indent=2) if getattr(a, "json", False) else cur["version"])
        elif a.cmd == "notes":
            n = notes(repo, current(repo)["base_tag"])
            print(json.dumps(n, indent=2))
        elif a.cmd == "stamp":
            cur = current(repo)
            cur["product"] = _product(repo)
            a.out.write_text(json.dumps(cur, indent=2) + "\n")
            print(f"{cur['product']} {cur['version']} → {a.out}")
    except VersionError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
