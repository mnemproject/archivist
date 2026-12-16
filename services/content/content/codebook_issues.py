"""Issues on a codebook: findings filed, triaged and closed in the book, beside the code they are about.

An issue is one JSON file in the codebook, `/git/issues/<n>.json`. Like a pull request (codebook_pr.py), every
change to it rides `RemoteHelper.push_status(extra=…)`: it is built on each attempt's FRESH view of origin and
lands as ONE anchored, CAS-pinned flip, rebuilt when origin moved. Numbering is decided on that fresh view
(highest + 1), so two agents filing at once get different numbers or one rebuilds.

The intended loop (2026-12-11): a security agent scans each codebook and FILES issues (with a `dedupe_key`
so the next scan does not file the same finding twice); a triage agent ASSIGNS one, fixes it on a branch,
opens a codebook pull request, LINKS it here, and `codebook-pr.py land N --closes <issue>` closes the issue in
the same flip that moves main.

    file      a numbered record, status open. Refused if an unclosed issue already carries the same dedupe_key.
    comment   append {by, at, body}
    assign    set the assignee (and the status: triaged | in_progress, default in_progress)
    link-pr   append an existing pull request's number to linked_pulls (open/triaged → in_progress)
    close     status closed, with a reason; `close_in` does the same inside a pull request's land

The record:
    {"number", "title", "body", "labels": [..], "severity": critical|high|medium|low|info|null,
     "filed_by", "filed_at", "source": {"agent", "run", ...} | null, "refs": {"paths": [..], "commit": sha|null},
     "dedupe_key": str|null, "status": open|triaged|in_progress|closed, "assignee": str|null,
     "linked_pulls": [n, ..], "comments": [{"by", "at", "body"}],
     "closed": {"by", "at", "reason", "pull": n|null} | null}

These are tool-side checks over book data: they stop slips, not a writer who edits `/git/issues` directly.
"""
from __future__ import annotations

import json
from typing import Callable, Optional

from .git_remote import RemoteError, RemoteHelper, View

ISSUES = "issues"
STATUSES = ("open", "triaged", "in_progress", "closed")
SEVERITIES = ("critical", "high", "medium", "low", "info")
MAX_COMMENT_BYTES = 64 * 1024
CLOSE_REASONS = ("fixed", "wontfix", "duplicate", "invalid")


def _dump(rec: dict) -> bytes:
    return (json.dumps(rec, indent=1, sort_keys=True) + "\n").encode()


def issue_path(n: int) -> str:
    return f"{ISSUES}/{n}.json"


def _numbers(view: View) -> list[int]:
    out = []
    for rel in view.git_files(ISSUES):
        name = rel.rsplit("/", 1)[-1]
        if name.endswith(".json") and name[:-5].isdigit():
            out.append(int(name[:-5]))
    return sorted(out)


def read_issue(view: View, n: int) -> dict:
    raw = view.git_read(issue_path(n))
    if raw is None:
        raise RemoteError(f"no issue #{n}")
    try:
        rec = json.loads(raw)
    except ValueError as e:
        raise RemoteError(f"issue #{n} is not valid JSON ({e})") from e
    if (not isinstance(rec, dict) or rec.get("number") != n or rec.get("status") not in STATUSES
            or not all(isinstance(rec.get(k), list) for k in ("labels", "linked_pulls", "comments"))):
        raise RemoteError(f"issue #{n} is malformed")
    return rec


def close_in(view: View, n: int, *, who: str, at: str, reason: str = "fixed",
             pull: Optional[int] = None) -> tuple[dict, dict]:
    """Close issue #n on `view` and return (record, {path: bytes}) for a caller to land in ITS flip (a pull
    request's land). Raises RemoteError if the issue is missing or already closed, so the caller's whole
    flip is refused rather than landing half of it."""
    if reason not in CLOSE_REASONS:
        raise RemoteError(f"reason must be one of {CLOSE_REASONS}")
    rec = read_issue(view, n)
    if rec["status"] == "closed":
        raise RemoteError(f"issue #{n} is already closed")
    rec["status"] = "closed"
    rec["closed"] = {"by": who, "at": at, "reason": reason, "pull": pull}
    if pull is not None and pull not in rec["linked_pulls"]:
        rec["linked_pulls"].append(pull)
    return rec, {issue_path(n): _dump(rec)}


class Issues:
    """Issues over one codebook, through the same helper (port + signer) that `git push origin` uses. `who`
    names the actor in records (the signing identity's ss58 address when live)."""

    def __init__(self, helper: RemoteHelper, *, who: str, now: Callable[[], str]):
        self.helper, self.who, self.now = helper, who, now

    # -- reads --
    def list(self, *, status: Optional[str] = None, label: Optional[str] = None,
             assignee: Optional[str] = None) -> list[dict]:
        view = self.helper.port.snapshot()
        recs = []
        for n in _numbers(view):
            try:
                recs.append(read_issue(view, n))
            except RemoteError:
                continue                       # one bad record must not hide the rest
        return [r for r in recs
                if (status is None or r.get("status") == status)
                and (label is None or label in (r.get("labels") or []))
                and (assignee is None or r.get("assignee") == assignee)]

    def show(self, n: int) -> dict:
        return read_issue(self.helper.port.snapshot(), n)

    # -- writes: each one flip --
    def _write(self, build: Callable[[View], tuple]) -> dict:
        box: dict = {}

        def extra(view: View, _status: dict):
            rec, note = build(view)
            box["rec"] = rec
            return {issue_path(rec["number"]): _dump(rec)}, note

        _status, outcome = self.helper.push_status([], extra=extra)
        if outcome not in ("fast_forward", "up_to_date"):
            raise RemoteError(f"origin kept moving ({outcome}); nothing was written — try again")
        return box["rec"]

    def _update(self, n: int, change: Callable[[dict], str]) -> dict:
        def build(view: View):
            rec = read_issue(view, n)
            return rec, change(rec)
        return self._write(build)

    def file(self, *, title: str, body: str = "", labels: Optional[list] = None,
             severity: Optional[str] = None, source: Optional[dict] = None, paths: Optional[list] = None,
             commit: Optional[str] = None, dedupe_key: Optional[str] = None) -> dict:
        if not title.strip():
            raise RemoteError("an issue needs a title")
        if severity is not None and severity not in SEVERITIES:
            raise RemoteError(f"severity must be one of {SEVERITIES}")

        def build(view: View):
            nums = _numbers(view)
            if dedupe_key:
                for m in nums:
                    try:
                        r = read_issue(view, m)
                    except RemoteError:
                        continue
                    if r.get("dedupe_key") == dedupe_key and r.get("status") != "closed":
                        raise RemoteError(f"#{m} is already filed for {dedupe_key} ({r['status']})")
            n = (nums or [0])[-1] + 1
            rec = {"number": n, "title": title, "body": body, "labels": sorted(set(labels or [])),
                   "severity": severity, "filed_by": self.who, "filed_at": self.now(), "source": source,
                   "refs": {"paths": list(paths or []), "commit": commit}, "dedupe_key": dedupe_key,
                   "status": "open", "assignee": None, "linked_pulls": [], "comments": [], "closed": None}
            return rec, f"issue #{n} filed: {title}"

        return self._write(build)

    def comment(self, n: int, body: str) -> dict:
        if not body.strip():
            raise RemoteError("an empty comment")
        if len(body.encode()) > MAX_COMMENT_BYTES:
            raise RemoteError(f"a comment is at most {MAX_COMMENT_BYTES} bytes")

        def change(rec):
            rec["comments"].append({"by": self.who, "at": self.now(), "body": body})
            return f"issue #{n} comment"
        return self._update(n, change)

    def assign(self, n: int, assignee: str, *, status: str = "in_progress") -> dict:
        if status not in ("triaged", "in_progress"):
            raise RemoteError("assign sets the status to triaged or in_progress")
        if not assignee:
            raise RemoteError("assign names an assignee")

        def change(rec):
            if rec["status"] == "closed":
                raise RemoteError(f"#{n} is closed")
            rec["assignee"], rec["status"] = assignee, status
            return f"issue #{n} assigned to {assignee} ({status})"
        return self._update(n, change)

    def link_pull(self, n: int, pull: int) -> dict:
        def build(view: View):
            if view.git_read(f"pulls/{pull}.json") is None:
                raise RemoteError(f"no pull request #{pull}")
            rec = read_issue(view, n)
            return rec, change(rec)

        def change(rec):
            if rec["status"] == "closed":
                raise RemoteError(f"#{n} is closed")
            if pull in rec["linked_pulls"]:
                raise RemoteError(f"#{n} already links pull #{pull}")
            rec["linked_pulls"].append(pull)
            if rec["status"] in ("open", "triaged"):
                rec["status"] = "in_progress"
            return f"issue #{n} linked to pull #{pull}"
        return self._write(build)

    def close(self, n: int, *, reason: str = "fixed", comment: str = "") -> dict:
        def build(view: View):
            rec, _ = close_in(view, n, who=self.who, at=self.now(), reason=reason)
            if comment.strip():
                rec["comments"].append({"by": self.who, "at": rec["closed"]["at"], "body": comment})
            return rec, f"issue #{n} closed ({reason})"
        return self._write(build)


def describe(rec: dict) -> str:
    sev = f" {rec['severity']}" if rec.get("severity") else ""
    who = f" → {rec['assignee']}" if rec.get("assignee") else ""
    pulls = f" pulls {','.join('#%d' % p for p in rec['linked_pulls'])}" if rec.get("linked_pulls") else ""
    labels = f" [{', '.join(rec['labels'])}]" if rec.get("labels") else ""
    return f"#{rec['number']} [{rec['status']}{sev}] {rec['title']}{labels}{who}{pulls}"


__all__ = ["Issues", "close_in", "describe", "read_issue", "issue_path", "STATUSES", "SEVERITIES",
           "CLOSE_REASONS"]
