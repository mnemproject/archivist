"""Pull requests on a codebook (B3 of the codebooks-as-origin plan): review without GitHub.

A pull request is one JSON file in the codebook, `/git/pulls/<n>.json`, beside the refs it is about. Every
change to it rides `RemoteHelper.push_status(extra=…)`, so it lands in the same anchored, CAS-pinned flip as
any ref it moves and is rebuilt on a fresh view when origin moved. Landing a pull request moves `main` AND
marks the record merged in ONE flip: there is never a merged main with an open record, or the reverse.

    open    source branch already pushed to origin → a numbered record (number = highest + 1, decided on the
            fresh view, so two opens racing get different numbers or one rebuilds)
    review  a verdict PINNED to the source's head sha in the book; `tests` records a command run against a
            clean checkout of that sha (exit code + the tail of its output)
    land    only an OPEN record whose LATEST review approves the source's CURRENT head, with no failing tests
            recorded for it, and only as a fast-forward of the target (the helper refuses anything else on
            the default branch). Anything newer pushed to the source after the approval needs a new review.
    close   an open record, not landed

The record:
    {"number", "title", "body", "source": "refs/heads/x", "target": "refs/heads/main", "head": sha at open,
     "base": target sha at open, "status": open|merged|closed, "opened_by", "opened_at",
     "reviews": [{"by", "at", "head", "verdict": approve|changes, "notes", "tests": {...}|null}],
     "merged": {"by", "at", "head", "target_before"} | null, "closed": {"by", "at"} | null,
     "closes": issue n (only when landed with closes=; that issue closes in the same flip),
     "comments": [{"by", "at", "body"}]    # optional, append-only; an old record without it reads as []}

AUTHOR != APPROVER (WK4, codebook_separation.py): `review` and `land` refuse an actor who opened the pull or
wrote commits on its branch, and an `agent`-kind address that lacks the `reviewer` capability. A PERSON may
pass `allow_self=True`; the review (or the merge) then carries `"override": "self"`. Slip-guards, not a wall.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
from typing import Any, Callable, Optional

from .codebook_issues import close_in
from .codebook_separation import (AGENT, OVERRIDE_SELF, Roster, agent_lacks_reviewer, clash, labels_of,
                                  listed_person)
from .git_remote import BOOK_CONFIG, DEFAULT_REF, PushSpec, RemoteError, RemoteHelper, View, _git, _git_env, _has_object

PULLS = "pulls"
VERDICTS = ("approve", "changes")
MAX_COMMENT_BYTES = 64 * 1024        # records are forever and every reader loads the whole record


def _dump(rec: dict) -> bytes:
    return (json.dumps(rec, indent=1, sort_keys=True) + "\n").encode()


def _numbers(view: View) -> list[int]:
    out = []
    for rel in view.git_files(PULLS):
        name = rel.rsplit("/", 1)[-1]
        if name.endswith(".json") and name[:-5].isdigit():
            out.append(int(name[:-5]))
    return sorted(out)


def read_pull(view: View, n: int) -> dict:
    raw = view.git_read(f"{PULLS}/{n}.json")
    if raw is None:
        raise RemoteError(f"no pull request #{n}")
    try:
        rec = json.loads(raw)
    except ValueError as e:
        raise RemoteError(f"pull request #{n} is not valid JSON ({e})") from e
    if not isinstance(rec, dict) or rec.get("number") != n:
        raise RemoteError(f"pull request #{n} is malformed")
    if "comments" in rec and not isinstance(rec["comments"], list):
        raise RemoteError(f"pull request #{n} is malformed")
    rec.setdefault("comments", [])                 # records written before WK15 have none
    return rec


def _ref(branch: str) -> str:
    return branch if branch.startswith("refs/") else f"refs/heads/{branch}"


class Pulls:
    """Pull requests over one codebook, through the same helper (and so the same port and signer) that
    `git push origin` uses. `who` names the actor in records (the signing identity's address when live)."""

    def __init__(self, helper: RemoteHelper, *, who: str, now: Callable[[], str],
                 roster: Optional[Roster] = None, known_as: tuple = (), allow_self: bool = False):
        """`roster` says which addresses are agents and what they may do (codebook_separation); `known_as` are
        other labels this actor commits under (a git author email); `allow_self` is a PERSON's override of
        author != approver (refused for an agent-kind address)."""
        self.helper, self.who, self.now = helper, who, now
        self.roster, self.known_as, self.allow_self = roster, tuple(known_as), allow_self

    # -- reads --
    def list(self, *, status: Optional[str] = None) -> list[dict]:
        view = self.helper.port.snapshot()
        recs = []
        for n in _numbers(view):
            try:
                recs.append(read_pull(view, n))
            except RemoteError:
                continue                       # one bad record must not hide the rest
        return [r for r in recs if status is None or r.get("status") == status]

    def show(self, n: int) -> dict:
        return read_pull(self.helper.port.snapshot(), n)

    # -- writes: each one flip --
    def _write(self, specs: list[PushSpec], build: Callable[[View], tuple], *,
               landing: bool = False) -> tuple[dict, dict]:
        """Run `build(view) -> (record, note[, more /git/ files])` on each attempt's fresh view and land them
        with `specs`.
        Returns (record, ref status). Raises RemoteError when a ref was refused or origin kept moving."""
        box: dict = {}

        def extra(view: View, _status: dict):
            rec, note, *more = build(view)
            box["rec"] = rec
            adds = {f"{PULLS}/{rec['number']}.json": _dump(rec)}
            for m in more:
                adds.update(m)
            return adds, note

        status, outcome = self.helper.push_status(specs, extra=extra, landing=landing)
        refused = [st for st in status.values() if st.startswith("error")]
        if refused:
            raise RemoteError("; ".join(refused))
        if outcome not in ("fast_forward", "up_to_date"):
            raise RemoteError(f"origin kept moving ({outcome}); nothing was written — try again")
        return box["rec"], status

    def open(self, source: str, *, title: str, body: str = "", target: str = DEFAULT_REF) -> dict:
        src, tgt = _ref(source), _ref(target)
        if src == tgt:
            raise RemoteError("a pull request needs a source branch other than its target")

        def build(view: View):
            refs = view.refs()
            if src not in refs:
                raise RemoteError(f"{src} is not on origin: push it first (git push origin {source})")
            for n in _numbers(view):
                try:
                    r = read_pull(view, n)
                except RemoteError:
                    continue
                if r.get("status") == "open" and r.get("source") == src and r.get("target") == tgt:
                    raise RemoteError(f"#{n} is already open for {src} → {tgt}")
            n = (_numbers(view) or [0])[-1] + 1
            rec = {"number": n, "title": title, "body": body, "source": src, "target": tgt,
                   "head": refs[src], "base": refs.get(tgt), "status": "open", "opened_by": self.who,
                   "opened_at": self.now(), "reviews": [], "merged": None, "closed": None}
            return rec, f"pull #{n} opened: {src} -> {tgt}"

        rec, _ = self._write([], build)
        return rec

    def review(self, n: int, *, verdict: str, head: str, notes: str = "",
               tests: Optional[dict] = None) -> dict:
        """Record a verdict pinned to `head` — the sha the reviewer actually looked at (REQUIRED: a verdict
        pinned to "whatever is current when it lands" would approve a push nobody read). It must still be the
        source's head in the book, and a test run must be of that same head."""
        if verdict not in VERDICTS:
            raise RemoteError(f"verdict must be one of {VERDICTS}")
        if not head:
            raise RemoteError("a review names the head it reviewed")
        if tests is not None and tests.get("head") != head:
            raise RemoteError(f"the tests ran on {str(tests.get('head'))[:12]}, not the reviewed head {head[:12]}")

        snap = self.helper.port.snapshot()
        self._need_objects(snap, head)                              # the commit authors are read locally
        try:                                                        # ...and the target's, for the merge base
            tip = snap.refs().get(read_pull(snap, n)["target"])
        except RemoteError:
            tip = None                                              # no such pull: the write below says so
        if tip:
            self._need_objects(snap, tip)

        def build(view: View):
            rec = read_pull(view, n)
            if rec["status"] != "open":
                raise RemoteError(f"#{n} is {rec['status']}")
            current = view.refs().get(rec["source"])
            if current is None:
                raise RemoteError(f"{rec['source']} is gone from origin")
            if head != current:
                raise RemoteError(f"#{n}'s source moved to {current[:12]} since {head[:12]} was reviewed")
            override = self._separation(rec, current, "review", view.refs().get(rec["target"]))
            entry = {"by": self.who, "at": self.now(), "head": current, "verdict": verdict,
                     "notes": notes, "tests": tests}
            if override:
                entry["override"] = override
            rec["reviews"].append(entry)
            return rec, f"pull #{n} review: {verdict} at {current}"

        rec, _ = self._write([], build)
        return rec

    def land(self, n: int, *, closes: Optional[int] = None) -> dict:
        """Fast-forward the target to the approved head. `closes` names a codebook issue closed (reason
        fixed, linked to this pull) IN THE SAME FLIP; a missing or already-closed issue refuses the land."""
        view = self.helper.port.snapshot()
        rec = read_pull(view, n)
        head = view.refs().get(rec["source"])
        if head is None:
            raise RemoteError(f"{rec['source']} is gone from origin")
        self._need_objects(view, head)
        if view.refs().get(rec["target"]):
            self._need_objects(view, view.refs()[rec["target"]])      # for the merge base of the author check

        def build(v: View):
            r = read_pull(v, n)
            refs = v.refs()
            if r["status"] != "open":
                raise RemoteError(f"#{n} is {r['status']}")
            if refs.get(r["source"]) != head:
                raise RemoteError(f"#{n}'s source moved while landing; review the new head")
            if not r["reviews"]:
                raise RemoteError(f"#{n} has no review")
            last = r["reviews"][-1]
            if last["verdict"] != "approve" or last["head"] != head:
                raise RemoteError(f"#{n}: the latest review must approve the current head {head[:12]} "
                                  f"(it is '{last['verdict']}' at {last['head'][:12]})")
            if any(rv["head"] == head and rv.get("tests") and not rv["tests"].get("passed")
                   for rv in r["reviews"]):
                raise RemoteError(f"#{n}: a test run recorded against {head[:12]} failed")
            if last.get("by") == r.get("opened_by") and not last.get("override"):
                raise RemoteError(f"#{n}: the approving review is by the pull's own author (author != approver)")
            override = self._separation(r, head, "land", refs.get(r["target"]))
            r["status"] = "merged"
            at = self.now()
            r["merged"] = {"by": self.who, "at": at, "head": head, "target_before": refs.get(r["target"])}
            if override:
                r["merged"]["override"] = override
            note = f"pull #{n} landed: {r['target']} -> {head}"
            if closes is None:
                return r, note
            _issue, files = close_in(v, closes, who=self.who, at=at, reason="fixed", pull=n)
            r["closes"] = closes
            return r, f"{note}; closes issue #{closes}", files

        rec, _ = self._write([PushSpec(force=False, src=head, dst=rec["target"])], build, landing=True)
        return rec

    def protect_main(self, on: bool) -> None:
        """Turn on (or off) `/git/config.json` protect_main: the helper then refuses any push that moves
        main except a `land`. A guard against slips by well-behaved tools — NOT a security boundary: the
        file is book data any writer of the book can change (enforcement belongs to the custodian)."""
        def extra(view: View, _status: dict):
            cfg = json.loads(view.git_read(BOOK_CONFIG) or b"{}")
            cfg["protect_main"] = bool(on)
            return {BOOK_CONFIG: _dump(cfg)}, f"protect_main = {bool(on)}"

        status, outcome = self.helper.push_status([], extra=extra)
        if outcome not in ("fast_forward", "up_to_date"):
            raise RemoteError(f"origin kept moving ({outcome}); nothing was written — try again")

    def close(self, n: int) -> dict:
        def build(view: View):
            rec = read_pull(view, n)
            if rec["status"] != "open":
                raise RemoteError(f"#{n} is {rec['status']}")
            rec["status"] = "closed"
            rec["closed"] = {"by": self.who, "at": self.now()}
            return rec, f"pull #{n} closed"

        rec, _ = self._write([], build)
        return rec

    def _branch_authors(self, rec: dict, head: str, target_tip: Optional[str] = None) -> set:
        """Author emails and names of the commits the branch adds: `merge-base(target, head)..head` (the target as
        it is NOW, so a commit that reached main after the pull opened and was merged into the branch is not
        counted as the branch's). Falls back to the base at open time, then to the head's whole history."""
        gd = self.helper.git_dir
        base = None
        if target_tip and _has_object(gd, target_tip):
            mb = _git(gd, "merge-base", target_tip, head, check=False).decode().strip()
            base = mb or None
        if base is None and rec.get("base") and _has_object(gd, rec["base"]):
            base = rec["base"]
        out = _git(gd, "log", "--format=%ae%n%an", f"{base}..{head}" if base else head, check=False)
        return {ln.strip() for ln in out.decode(errors="replace").splitlines() if ln.strip()}

    def _separation(self, rec: dict, head: str, action: str, target_tip: Optional[str] = None) -> Optional[str]:
        """Refuse (RemoteError) when `self.who` may not `action` this pull; return OVERRIDE_SELF when a person's
        override applied, else None. The override fails closed: it needs a roster listing the actor as a person."""
        n = rec["number"]
        if agent_lacks_reviewer(self.roster, self.who):
            raise RemoteError(f"#{n}: {self.who} is an agent without the reviewer capability and cannot {action}")
        why = clash(labels_of(self.roster, self.who, self.known_as), rec.get("opened_by", ""),
                    self._branch_authors(rec, head, target_tip))
        if not why:
            return None
        if self.allow_self and listed_person(self.roster, self.who):
            return OVERRIDE_SELF
        hint = "" if not self.allow_self else " (--self-review needs a roster that lists you as a person)"
        raise RemoteError(f"#{n}: {self.who} {why}, so it cannot {action} it (author != approver){hint}")

    def comment(self, n: int, body: str) -> dict:
        """Append {by, at, body} to the pull's comment thread: ONE signed flip, like issue comments. Allowed on
        an open, merged or closed pull; never edits or deletes; does not touch the head or the reviews, so
        it never invalidates an approval. Records are forever: no secrets, keys or exploit payloads."""
        if not isinstance(body, str) or not body.strip():
            raise RemoteError("an empty comment")
        if len(body.encode()) > MAX_COMMENT_BYTES:
            raise RemoteError(f"a comment is at most {MAX_COMMENT_BYTES} bytes; put the long text in a file in the code")

        def build(view: View):
            rec = read_pull(view, n)
            rec["comments"].append({"by": self.who, "at": self.now(), "body": body})
            return rec, f"pull #{n} comment"

        rec, _ = self._write([], build)
        return rec

    def _need_objects(self, view: View, sha: str) -> None:
        """Landing pushes `sha` from the local repo: make sure its objects are here (from the bundles)."""
        self.helper._view = view
        self.helper.fetch([sha])


def run_tests(git_dir: str, head: str, command: str, *, tail_lines: int = 40,
              timeout: int = 3600) -> dict:
    """Run `command` in a clean detached checkout of `head` (never the reviewer's working tree), with NO
    MNEM_* in its environment (the code under review must never see the operator's relay token or seed),
    in its own process group (a timeout kills the whole tree, not only the shell). Returns what a review
    records — the command, the head, the exit code and `passed` — plus `tail`, the output's last lines, which
    the CLI shows locally and does NOT put in the record (test output can carry anything; the chain is forever)."""
    with tempfile.TemporaryDirectory() as d:
        wt = os.path.join(d, "wt")
        _git(git_dir, "worktree", "add", "-q", "--detach", wt, head)
        try:
            p = subprocess.Popen(command, shell=True, cwd=wt, env=_git_env(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
            try:
                out, _ = p.communicate(timeout=timeout)
                code = p.returncode
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                out, _ = p.communicate()
                out = (out or "") + f"\n[timed out after {timeout}s]"
                code = -9
            return {"command": command, "head": head, "exit": code, "passed": code == 0,
                    "tail": "\n".join((out or "").splitlines()[-tail_lines:])}
        finally:
            _git(git_dir, "worktree", "remove", "--force", wt, check=False)
            _git(git_dir, "worktree", "prune", check=False)


def for_record(tests: Optional[dict]) -> Optional[dict]:
    """What of a test run goes on chain: everything but the output."""
    return None if tests is None else {k: v for k, v in tests.items() if k != "tail"}


def describe(rec: dict) -> str:
    last = rec["reviews"][-1] if rec["reviews"] else None
    rv = f"{last['verdict']} @ {last['head'][:12]}" if last else "unreviewed"
    nc = len(rec.get("comments") or [])
    cm = f"; {nc} comment{'s' if nc != 1 else ''}" if nc else ""
    return (f"#{rec['number']} [{rec['status']}] {rec['title']}  "
            f"({rec['source'].replace('refs/heads/', '')} → {rec['target'].replace('refs/heads/', '')}; {rv}{cm})")


__all__ = ["Pulls", "run_tests", "for_record", "describe", "read_pull"]
