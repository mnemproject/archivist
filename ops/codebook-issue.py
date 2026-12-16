#!/usr/bin/env python3
"""Issues on a codebook — findings filed and triaged in the book (see services/content/content/codebook_issues.py).

Run inside a checkout wired to its codebook (ops/codebook-remote.py wire); `--remote` picks the codebook remote
when the checkout has several (default origin):

    ops/codebook-issue.py open --title "…" [--body-file f.md] [--label security] [--severity high] \\
        [--path services/x.py] [--commit <sha>] [--agent security-scan --run <id>] [--dedupe-key <k>]
    ops/codebook-issue.py list [--all | --status triaged] [--label security] [--assignee <ss58>]
    ops/codebook-issue.py show 7                     # the record as JSON
    ops/codebook-issue.py comment 7 --body "…"
    ops/codebook-issue.py assign 7 [--to <ss58>] [--triaged]   # default: yourself, in_progress
    ops/codebook-issue.py link-pr 7 3
    ops/codebook-issue.py close 7 [--reason fixed|wontfix|duplicate|invalid] [--comment "…"]

To close an issue with the fix that lands it: `ops/codebook-pr.py land 3 --closes 7` (one flip).

Every write is ONE chain write signed by the machine's active vault identity for the codebook's deployment
(`remote.<r>.mnemidentity` to pick another), exactly as `git push` and `ops/codebook-pr.py` sign. Records are
forever: never put secrets, keys or exploit payloads in a title, body or comment.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

_OPS = os.path.dirname(os.path.realpath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))

from content.codebook_issues import CLOSE_REASONS, SEVERITIES, STATUSES, Issues, describe  # noqa: E402
from content.git_remote import RemoteError  # noqa: E402


def _pr_cli():
    """ops/codebook-pr.py, for its remote + identity resolution (one place, so both tools sign the same way)."""
    loader = SourceFileLoader("codebook_pr_cli", os.path.join(_OPS, "codebook-pr.py"))
    mod = module_from_spec(spec_from_loader("codebook_pr_cli", loader))
    loader.exec_module(mod)
    return mod


def issues_for(repo: str, remote: str = "origin") -> Issues:
    pr = _pr_cli()
    helper, who, _git_dir = pr.resolve(repo, remote)
    return Issues(helper, who=who, now=pr.now)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-C", dest="repo", default=".", help="the wired checkout (default: here)")
    ap.add_argument("--remote", default="origin", help="the codebook remote (default: origin)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open")
    o.add_argument("--title", required=True)
    o.add_argument("--body", default="")
    o.add_argument("--body-file")
    o.add_argument("--label", action="append", default=[])
    o.add_argument("--severity", choices=SEVERITIES)
    o.add_argument("--path", action="append", default=[], help="a file the issue is about (repeatable)")
    o.add_argument("--commit", help="the commit the finding was made at")
    o.add_argument("--agent", help="the filing agent's slug (goes in source)")
    o.add_argument("--run", help="the filing run's id (goes in source)")
    o.add_argument("--dedupe-key", help="refuse if an unclosed issue already has this key")
    ls = sub.add_parser("list")
    g = ls.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="closed too")
    g.add_argument("--status", choices=STATUSES)
    ls.add_argument("--label")
    ls.add_argument("--assignee")
    sub.add_parser("show").add_argument("number", type=int)
    c = sub.add_parser("comment")
    c.add_argument("number", type=int)
    c.add_argument("--body", required=True)
    s = sub.add_parser("assign")
    s.add_argument("number", type=int)
    s.add_argument("--to", help="the assignee (default: the signing identity)")
    s.add_argument("--triaged", action="store_true", help="status triaged instead of in_progress")
    lp = sub.add_parser("link-pr")
    lp.add_argument("number", type=int)
    lp.add_argument("pull", type=int)
    cl = sub.add_parser("close")
    cl.add_argument("number", type=int)
    cl.add_argument("--reason", choices=CLOSE_REASONS, default="fixed")
    cl.add_argument("--comment", default="")
    a = ap.parse_args(argv)

    # everything for a reader goes to `out`; kilai's progress prints go to stderr, so `show N | jq` parses
    out, sys.stdout = sys.stdout, sys.stderr
    try:
        return _run(a, out)
    finally:
        sys.stdout = out


def _run(a, out) -> int:
    issues = issues_for(os.path.abspath(a.repo), a.remote)
    try:
        if a.cmd == "list":
            status = None if a.all else a.status
            for rec in issues.list(status=status, label=a.label, assignee=a.assignee):
                if a.all or a.status or rec["status"] != "closed":
                    print(describe(rec), file=out)
            return 0
        if a.cmd == "show":
            print(json.dumps(issues.show(a.number), indent=1, sort_keys=True), file=out)
            return 0
        if a.cmd == "open":
            body = open(a.body_file).read() if a.body_file else a.body
            source = {k: v for k, v in (("agent", a.agent), ("run", a.run)) if v} or None
            rec = issues.file(title=a.title, body=body, labels=a.label, severity=a.severity, source=source,
                              paths=a.path, commit=a.commit, dedupe_key=a.dedupe_key)
        elif a.cmd == "comment":
            rec = issues.comment(a.number, a.body)
        elif a.cmd == "assign":
            rec = issues.assign(a.number, a.to or issues.who, status="triaged" if a.triaged else "in_progress")
        elif a.cmd == "link-pr":
            rec = issues.link_pull(a.number, a.pull)
        else:
            rec = issues.close(a.number, reason=a.reason, comment=a.comment)
    except RemoteError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    print(describe(rec), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
