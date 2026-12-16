#!/usr/bin/env python3
"""The release checklist runner (docs/release-checklist-plan.md, stage 1 chunk C1).

    ops/release-checklist.py list [--json]
    ops/release-checklist.py run <id> [--commit SHA] [--json] [--no-record]
    ops/release-checklist.py status [--commit SHA] [--json]

The checks are data (ops/release-checklist.json); each is a Python module under ops/ with `run(ctx) -> Outcome`
(ops/release_checks/core.py). `run` executes one check and prints a result record
{id, commit, started_at, finished_at, outcome, evidence}; an exception, a bad return, or a secret- or email-shaped
evidence string becomes outcome `error`, never `pass`. Records are appended as JSON lines to
$MNEM_CHECKLIST_DIR/<commit>.jsonl (default ~/.cache/mnem-release-checklist/). `status` reads the latest record
per check for a commit and exits 0 only when every required check is a `pass` (a missing, failed, errored or
skipped required check is red; an advisory one is reported and never blocks). No machine or signature yet: that is
stage 2. Stdlib only, Python 3.9+.

`run` exits 0 pass, 1 fail, 2 error, 3 skipped; 64 for a usage problem (unknown id, no commit)."""
import argparse
import datetime
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from release_checks.core import Ctx, Outcome, OUTCOMES, MAX_EVIDENCE, Result, guard_evidence  # noqa: E402

CHECKLIST = os.path.join(HERE, "release-checklist.json")
STAGES = ("self", "src", "build", "pub")
SEVERITIES = ("required", "advisory")
EXIT = {"pass": 0, "fail": 1, "error": 2, "skipped": 3}


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_checks(path=CHECKLIST):
    with open(path) as f:
        data = json.load(f)
    checks = data["checks"]
    seen = set()
    for c in checks:
        for k in ("id", "stage", "severity", "module", "what"):
            if not isinstance(c.get(k), str) or not c[k]:
                raise ValueError("check %r: missing %s" % (c.get("id"), k))
        if c["stage"] not in STAGES or c["severity"] not in SEVERITIES:
            raise ValueError("check %s: bad stage or severity" % c["id"])
        if c["id"] in seen:
            raise ValueError("duplicate check id %s" % c["id"])
        seen.add(c["id"])
    return checks


def results_dir():
    # ship-closure: optional (the results cache lives outside the repo and is created on demand)
    return os.environ.get("MNEM_CHECKLIST_DIR") or os.path.join(os.path.expanduser("~"), ".cache",
                                                                "mnem-release-checklist")


def results_file(commit):
    if not commit or any(ch not in "0123456789abcdef" for ch in commit):
        raise ValueError("a commit must be a lowercase hex sha")
    return os.path.join(results_dir(), commit + ".jsonl")  # ship-closure: optional (a file in the results cache outside the repo, named by commit)


def is_built(check):
    try:
        return importlib.util.find_spec(check["module"]) is not None
    except (ImportError, ValueError):
        return False


def run_check(check, commit, root=ROOT, env=None):
    """Run one check and return its Result. Never raises for a check's own failure."""
    started = now()
    outcome, evidence = "error", ""
    scratch = tempfile.mkdtemp(prefix="mnem-check-")
    try:
        try:
            if not is_built(check):  # find_spec only: nothing of the module runs yet
                raise ModuleNotFoundError("check module not built", name=check["module"])
            mod = importlib.import_module(check["module"])
            fn = getattr(mod, "run")
        except ModuleNotFoundError as e:
            mod_name = check["module"]
            if e.name and (mod_name == e.name or mod_name.startswith(e.name + ".")):
                outcome, evidence = "error", "check module %s is not built here" % mod_name
            else:  # the module exists but one of ITS imports is missing: a broken check, not a missing one
                outcome, evidence = "error", "check module %s failed to import (%s)" % (mod_name, type(e).__name__)
        except AttributeError:
            outcome, evidence = "error", "check module %s has no run(ctx)" % check["module"]
        except (Exception, SystemExit) as e:  # exists but cannot be imported (or exits at import): a broken check
            outcome, evidence = "error", "check module %s failed to import (%s)" % (check["module"], type(e).__name__)
        else:
            ctx = Ctx(root=root, commit=commit, scratch=scratch, env=dict(os.environ if env is None else env))
            try:
                res = fn(ctx)
            except (Exception, SystemExit) as e:
                # the type only: an exception message can carry a value the guard would not catch
                outcome, evidence = "error", "check raised %s" % type(e).__name__
            else:
                if not isinstance(res, Outcome) or res.outcome not in OUTCOMES or not isinstance(res.evidence, str):
                    outcome, evidence = "error", "check returned something that is not a valid outcome"
                else:
                    outcome, evidence = res.outcome, res.evidence
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if len(evidence) > MAX_EVIDENCE:
        evidence = evidence[:MAX_EVIDENCE - 14] + " ...[truncated]"
    rule = guard_evidence(evidence)
    if rule:
        outcome, evidence = "error", "evidence blocked: it matched the %s rule (value not shown)" % rule
    return Result(id=check["id"], commit=commit, started_at=started, finished_at=now(), outcome=outcome,
                  evidence=evidence)


def record(result):
    path = results_file(result.commit)
    os.makedirs(os.path.dirname(path), exist_ok=True)  # ship-closure: optional (the results cache folder outside the repo, created on demand)
    with open(path, "a") as f:  # ship-closure: optional (the results cache is outside the repo)
        f.write(json.dumps(result.to_dict(), sort_keys=True) + "\n")
    return path


def load_results(commit):
    """Latest record per check id for `commit` (later lines win). A damaged line is skipped, not trusted."""
    latest = {}
    try:
        with open(results_file(commit)) as f:  # ship-closure: optional (no results yet is a normal state)
            lines = f.readlines()
    except FileNotFoundError:
        return latest
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("commit") == commit and r.get("outcome") in OUTCOMES and r.get("id"):
            latest[r["id"]] = r
    return latest


def status(checks, commit):
    """({id: (state, evidence)}, green). state: pass | fail | error | skipped | missing."""
    latest = load_results(commit)
    rows, green = [], True
    for c in checks:
        r = latest.get(c["id"])
        state = r["outcome"] if r else "missing"
        if c["severity"] == "required" and state != "pass":
            green = False
        rows.append({"id": c["id"], "severity": c["severity"], "state": state,
                     "evidence": r.get("evidence", "") if r else ""})
    return rows, green


def _git(*args):
    try:
        p = subprocess.run(["git", "-C", ROOT] + list(args), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def resolve_commit(arg, need_checkout):
    """The full sha for `arg` (None: HEAD). A `run` judges the checked-out tree, so it must be for the commit that
    is checked out and the tree must be clean (tracked files); `status` only reads records, so any full sha
    will do. Exits 64 with a message otherwise, never a traceback."""
    head = _git("rev-parse", "--verify", "HEAD^{commit}")
    if arg is None:
        sha = head
    elif not need_checkout and re.fullmatch(r"[0-9a-f]{40}", arg):
        return arg
    else:
        sha = _git("rev-parse", "--verify", "--end-of-options", arg + "^{commit}")
    if not sha:
        print("no such commit: %r (or not inside a git checkout)" % arg, file=sys.stderr)
        sys.exit(64)
    if need_checkout:
        if sha != head:
            print("refusing: %s is not the checked-out commit (%s); check it out first, a result must be for the "
                  "code that ran" % (sha[:12], (head or "none")[:12]), file=sys.stderr)
            sys.exit(64)
        if _git("status", "--porcelain", "--untracked-files=no"):
            print("refusing: tracked files are modified; a result must be for the commit, not an edited tree",
                  file=sys.stderr)
            sys.exit(64)
    return sha


def _commit_arg(args, need_checkout):
    return resolve_commit(args.commit, need_checkout)


def cmd_list(args, checks):
    if args.json:
        print(json.dumps([dict(c, built=is_built(c)) for c in checks], indent=2))
        return 0
    for c in checks:
        print("%-14s %-8s %-6s %s  %s" % (c["id"], c["severity"], "built" if is_built(c) else "-", c["stage"],
                                          c["what"]))
    return 0


def cmd_run(args, checks):
    by_id = {c["id"]: c for c in checks}
    if args.id not in by_id:
        print("unknown check id: %s (see `list`)" % args.id, file=sys.stderr)
        return 64
    commit = _commit_arg(args, True)
    result = run_check(by_id[args.id], commit)
    if not args.no_record:
        record(result)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print("%s  %s  %s" % (result.outcome.upper(), result.id, result.evidence))
    return EXIT[result.outcome]


def cmd_status(args, checks):
    commit = _commit_arg(args, False)
    rows, green = status(checks, commit)
    if args.json:
        print(json.dumps({"commit": commit, "green": green, "checks": rows}, indent=2))
    else:
        print("commit %s" % commit)
        for r in rows:
            mark = "ok " if r["state"] == "pass" else ("RED" if r["severity"] == "required" else "adv")
            print("  %s %-14s %-8s %-8s %s" % (mark, r["id"], r["severity"], r["state"], r["evidence"]))
        req = [r for r in rows if r["severity"] == "required"]
        print("%d of %d required checks green: %s" % (sum(r["state"] == "pass" for r in req), len(req),
                                                      "GREEN" if green else "RED"))
    return 0 if green else 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="release-checklist", description=__doc__.split("\n")[0])
    p.add_argument("--checklist", default=CHECKLIST, help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("run")
    s.add_argument("id")
    s.add_argument("--commit")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-record", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("--commit")
    s.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    checks = load_checks(args.checklist)
    return {"list": cmd_list, "run": cmd_run, "status": cmd_status}[args.cmd](args, checks)


if __name__ == "__main__":
    sys.exit(main())
