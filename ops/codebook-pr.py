#!/usr/bin/env python3
"""Pull requests on a codebook — review without GitHub (B3; see services/content/content/codebook_pr.py).

Run inside a checkout wired to its codebook (ops/codebook-remote.py wire):

    git push origin my-branch
    ops/codebook-pr.py open my-branch --title "…" [--body-file notes.md]
    ops/codebook-pr.py list [--all]
    ops/codebook-pr.py show 3                       # the record, the HEAD under review, its log + --stat
    ops/codebook-pr.py review 3 --head <sha> --approve --test ".venv/bin/python -m pytest tests -q"
    ops/codebook-pr.py land 3                       # main fast-forwards + the record says merged, ONE flip
    ops/codebook-pr.py land 3 --closes 7            # ... and codebook issue #7 closes in that same flip
    ops/codebook-pr.py comment 3 --body "…"         # a signed comment on the PR; one flip; never invalidates a review
    ops/codebook-pr.py close 3
    ops/codebook-pr.py verify                       # read-only: merged PRs where the approver/lander is the author, or main moved outside a land
    ops/codebook-pr.py protect-main on|off          # the helper then refuses pushes that move main, except land

`review --head` is the sha `show` printed: the verdict is for THAT code, and is refused if the branch has moved
since. A test run's exit code is recorded; its output is printed here and never written to the chain.
AUTHOR != APPROVER: `review` and `land` refuse the pull's opener, anyone who wrote commits on its branch (by
the roster's address and aliases), and an agent-kind address without the reviewer capability (who is an agent
comes from `--roster FILE`, or `git config remote.<r>.mnemroster`; unlisted = a person for these rules). A
PERSON can override with `--self-review`, recorded in the review/merge; it fails CLOSED: it works only when a
roster is present and lists you as a person. `verify` is the custodian-side detective: it reports a landed PR whose
approver or lander is its author and a main that moved outside a land; it cannot undo anything.
The checks are made by this tool on the codebook's data, so they guard against slips, NOT against a writer
who edits the records or refs directly (that writer holds a seat; the chain gate is the seat).

Every write is a chain write signed by the machine's active identity for the codebook's deployment (the
standing authorisation of 2026-11-30 covers pushes, reviews and landing). A review pins the head it saw;
anything pushed to the branch afterwards needs a new review before it can land.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

_OPS = os.path.dirname(os.path.realpath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))

from content.codebook_pr import Pulls, describe, for_record, run_tests  # noqa: E402
from content.codebook_separation import RosterError, roster_from_file  # noqa: E402
from content.codebook_verify import verify_pulls  # noqa: E402
from content.git_remote import RemoteError, RemoteHelper  # noqa: E402


def _helper_module():
    loader = SourceFileLoader("git_remote_mnem", os.path.join(_OPS, "git-remote-mnem"))
    mod = module_from_spec(spec_from_loader("git_remote_mnem", loader))
    loader.exec_module(mod)
    return mod


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


def resolve(repo: str, remote: str = "origin") -> tuple[RemoteHelper, str, str]:
    """(helper, who, git_dir) for a wired checkout: the codebook behind `remote` and the identity that signs
    for it. Shared with ops/codebook-issue.py so both tools sign exactly as `git push` does."""
    os.chdir(repo)
    url = git("remote", "get-url", remote)
    if not url.startswith(("mnem::", "mnem://")):
        raise SystemExit(f"{remote} is {url}, not a codebook — wire it first (ops/codebook-remote.py wire)")
    git_dir = os.path.abspath(git("rev-parse", "--git-dir"))
    port = _helper_module().port_for(remote, url)
    email = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True).stdout.strip()
    who = getattr(port, "who", None) or email or "unknown"
    return RemoteHelper(port, git_dir, log=sys.stderr), who, git_dir


def _roster(path: str, remote: str):
    """The roster named by --roster (already absolute: resolved before any chdir) or by
    `git config remote.<r>.mnemroster` (relative to the checkout). Raises RosterError."""
    if not path:
        path = subprocess.run(["git", "config", "--get", f"remote.{remote}.mnemroster"],
                              capture_output=True, text=True).stdout.strip()
        path = os.path.abspath(path) if path else ""
    return roster_from_file(path) if path else None


def pulls_for(repo: str, remote: str = "origin", *, roster_path: str = "",
              allow_self: bool = False) -> tuple[Pulls, str]:
    """Raises RosterError for a roster that cannot be read or trusted."""
    helper, who, git_dir = resolve(repo, remote)
    return Pulls(helper, who=who, now=now, roster=_roster(roster_path, remote), allow_self=allow_self), git_dir


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-C", dest="repo", default=".", help="the wired checkout (default: here)")
    ap.add_argument("--remote", default="origin", help="the codebook remote (default: origin)")
    ap.add_argument("--roster", default="", help="JSON {address: {kind, capabilities, aliases}} saying who is an "
                    "agent and who may review (default: git config remote.<r>.mnemroster)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open")
    o.add_argument("branch")
    o.add_argument("--title", required=True)
    o.add_argument("--body", default="")
    o.add_argument("--body-file")
    o.add_argument("--target", default="main")
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true", help="merged and closed too")
    for name in ("show", "close"):
        sub.add_parser(name).add_argument("number", type=int)
    ld = sub.add_parser("land")
    ld.add_argument("number", type=int)
    ld.add_argument("--closes", type=int, help="a codebook issue to close (fixed) in the same flip")
    ld.add_argument("--self-review", action="store_true",
                    help="a PERSON overrides author != approver (recorded in the merge); refused for an agent")
    cm = sub.add_parser("comment")
    cm.add_argument("number", type=int)
    cm.add_argument("--body", default="")
    cm.add_argument("--body-file")
    sub.add_parser("verify")
    rv = sub.add_parser("review")
    rv.add_argument("number", type=int)
    g = rv.add_mutually_exclusive_group(required=True)
    g.add_argument("--approve", action="store_true")
    g.add_argument("--changes", action="store_true")
    rv.add_argument("--head", required=True, help="the sha you reviewed (from `show`)")
    rv.add_argument("--notes", default="")
    rv.add_argument("--test", help="a command run in a clean checkout of the head; its exit code is recorded")
    rv.add_argument("--timeout", type=int, default=3600)
    rv.add_argument("--self-review", action="store_true",
                    help="a PERSON overrides author != approver (recorded in the review); refused for an agent")
    pm = sub.add_parser("protect-main")
    pm.add_argument("state", choices=("on", "off"))
    a = ap.parse_args(argv)
    if a.roster:
        a.roster = os.path.abspath(a.roster)           # before `resolve` changes directory

    # EVERYTHING this tool prints for a reader goes to `out`; anything else that prints (kilai's progress on
    # every fresh view, the stacks) goes to stderr, so `show N | jq` stays parseable
    out, sys.stdout = sys.stdout, sys.stderr
    try:
        return _run(a, out)
    finally:
        sys.stdout = out


def _run(a, out) -> int:
    try:
        pulls, git_dir = pulls_for(os.path.abspath(a.repo), a.remote, roster_path=a.roster,
                                   allow_self=getattr(a, "self_review", False))
    except RosterError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    try:
        if a.cmd == "open":
            body = open(a.body_file).read() if a.body_file else a.body
            rec = pulls.open(a.branch, title=a.title, body=body, target=a.target)
        elif a.cmd == "list":
            for rec in pulls.list(status=None if a.all else "open"):
                print(describe(rec), file=out)
            return 0
        elif a.cmd == "show":
            view = pulls.helper.port.snapshot()
            rec = pulls.show(a.number)
            head = view.refs().get(rec["source"])
            print(json.dumps({**rec, "current_head": head}, indent=1, sort_keys=True), file=out)
            if head and rec["status"] == "open":
                pulls._need_objects(view, head)
                base = rec["base"] or head
                print(f"\nreview this head: {head}", file=sys.stderr)
                print(git("log", "--oneline", f"{base}..{head}"), file=sys.stderr)
                print(git("diff", "--stat", f"{base}...{head}"), file=sys.stderr)
            return 0
        elif a.cmd == "verify":
            return _verify(pulls, git_dir, out)
        elif a.cmd == "comment":
            if a.body and a.body_file:
                raise RemoteError("give --body or --body-file, not both")
            body = open(a.body_file).read() if a.body_file else a.body
            rec = pulls.comment(a.number, body)
        elif a.cmd == "protect-main":
            pulls.protect_main(a.state == "on")
            print(f"protect_main = {a.state}", file=out)
            return 0
        elif a.cmd == "review":
            tests = None
            if a.test:
                pulls._need_objects(pulls.helper.port.snapshot(), a.head)
                tests = run_tests(git_dir, a.head, a.test, timeout=a.timeout)
                print(tests["tail"], file=sys.stderr)
                print(f"tests: exit {tests['exit']} ({'passed' if tests['passed'] else 'FAILED'})", file=sys.stderr)
            rec = pulls.review(a.number, verdict="approve" if a.approve else "changes", notes=a.notes,
                               tests=for_record(tests), head=a.head)
        elif a.cmd == "land":
            rec = pulls.land(a.number, closes=a.closes)
        else:
            rec = pulls.close(a.number)
    except RemoteError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    print(describe(rec), file=out)
    return 0


def _verify(pulls, git_dir, out) -> int:
    """Read-only. Fetches what it needs to compare main with the lands; exit 1 on any violation."""
    view = pulls.helper.port.snapshot()
    for rec in pulls.list(status="merged"):
        head = (rec.get("merged") or {}).get("head")
        if head:
            pulls._need_objects(view, head)
    tip = view.refs().get("refs/heads/main")
    if tip:
        pulls._need_objects(view, tip)

    def is_ancestor(old, new):
        return subprocess.run(["git", "--git-dir", git_dir, "merge-base", "--is-ancestor", old, new],
                              capture_output=True).returncode == 0

    def authors_of(rec):
        m = rec.get("merged")
        return pulls._branch_authors(rec, m["head"], m.get("target_before")) if m else set()

    findings = verify_pulls(view, roster=pulls.roster, authors_of=authors_of, is_ancestor=is_ancestor)
    for f in findings:
        print(f"{f['severity']}: {f['code']}: {f['detail']}", file=out)
    bad = [f for f in findings if f["severity"] == "violation"]
    print(f"{len(bad)} violation(s), {len(findings) - len(bad)} other finding(s)", file=out)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
