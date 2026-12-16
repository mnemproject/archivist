"""src.deps: a dependency vulnerability audit of every pinned requirement, with a known-ignored list in the repo.

Finds every requirements*.txt at the commit, keeps the exact pins (`name==version`; hashes, markers and extras are
dropped, loose specifiers are only counted), and runs `pip-audit --no-deps --disable-pip` over each file. That
audits the pinned set itself, offline from pip, against PyPI's advisory data; transitive packages are covered
only where the file already lists them (the hashed files are fully expanded lock files). A package PyPI does not
know (the private mnem-core wheel) is reported as skipped by pip-audit and counted, not failed.

ops/release-checklist-deps-ignore.json lists accepted advisories: {id, reason, expires YYYY-MM-DD}. An ignore
matches the advisory id or any alias. An EXPIRED or malformed entry fails the check even if it is unused. A missing
pip-audit is `error`, never `pass`. Evidence: file, counts, `package==version advisory-id`; never advisory text."""
import datetime
import json
import os
import re
import shutil
import subprocess

from release_checks import gitfiles
from release_checks.core import error, fail, ok

IGNORE_FILE = "ops/release-checklist-deps-ignore.json"
REQ_NAME = re.compile(r"(^|/)requirements[^/]*\.txt$", re.I)
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([A-Za-z0-9][A-Za-z0-9._!+-]*)(?:\s|;|$)")
SPEC = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[^\]]*\])?\s*(?:[<>=!~]|@|$)")


def today():
    return datetime.date.today()


def run_pip_audit(argv, cwd, env):
    """-> (returncode, stdout). Replaced in tests; a fake must answer like pip-audit (exit 1 on vulns)."""
    p = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
    return p.returncode, p.stdout


def parse_requirements(text):
    """-> (pins [(name, version)], unpinned count). Continuations joined, comments and option lines skipped."""
    joined, cur = [], ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        joined.append(cur + line)
        cur = ""
    if cur:
        joined.append(cur)
    pins, unpinned = [], 0
    for line in joined:
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        if not line or line.startswith("-"):
            continue
        m = PIN.match(line)
        if m and "*" not in m.group(2):
            pins.append((m.group(1), m.group(2)))
        elif SPEC.match(line):
            unpinned += 1
    return pins, unpinned


def load_ignores(root, commit):
    """-> (active {id: reason}, problems [str]). Problems are expired or malformed entries. Read FROM THE COMMIT,
    never the working tree: an uncommitted edit cannot make the commit pass."""
    try:
        entries = json.loads(gitfiles.read_text(root, commit, IGNORE_FILE) or "")["ignores"]
        if not isinstance(entries, list):
            raise TypeError
    except (gitfiles.GitError, ValueError, KeyError, TypeError):
        raise RuntimeError("the ignore list %s is missing or unreadable at this commit" % IGNORE_FILE)
    active, problems = {}, []
    for i, e in enumerate(entries):
        try:
            vid, reason, exp = e["id"], e["reason"], datetime.date.fromisoformat(e["expires"])
            if not (isinstance(vid, str) and vid and isinstance(reason, str) and reason.strip()):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            problems.append("ignore entry %d is malformed (needs id, reason, expires YYYY-MM-DD)" % i)
            continue
        if exp < today():
            problems.append("ignore %s expired %s" % (vid, exp.isoformat()))
        else:
            active[vid] = reason
    return active, problems


def run(ctx):
    if not shutil.which("pip-audit", path=ctx.env.get("PATH")):
        return error("pip-audit is not installed here (pip install pip-audit); nothing was audited")
    try:
        active, problems = load_ignores(ctx.root, ctx.commit)
        files = [p for p in gitfiles.list_files(ctx.root, ctx.commit) if REQ_NAME.search(p)]
        texts = {p: gitfiles.read_text(ctx.root, ctx.commit, p) for p in files}
    except (RuntimeError, gitfiles.GitError) as e:
        return error(str(e))
    total_pins = total_unpinned = total_skipped = 0
    findings, used, notes = [], set(), []
    for n, path in enumerate(files):
        if texts[path] is None:
            problems.append("%s is unreadable" % path)
            continue
        pins, unpinned = parse_requirements(texts[path])
        total_unpinned += unpinned
        if not pins:
            notes.append("%s: no exact pins (%d loose)" % (path, unpinned))
            continue
        req = os.path.join(ctx.scratch, "req-%d.txt" % n)
        with open(req, "w") as f:
            f.write("".join("%s==%s\n" % pv for pv in pins))
        argv = ["pip-audit", "--requirement", req, "--no-deps", "--disable-pip", "--format", "json",
                "--progress-spinner", "off"]
        try:
            rc, out = run_pip_audit(argv, ctx.scratch, ctx.env)
            report = json.loads(out)
            deps = report["dependencies"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            return error("pip-audit gave no readable report for %s (exit %s)" % (path, locals().get("rc", "?")))
        total_pins += len(pins)
        for d in deps:
            if d.get("skip_reason"):
                total_skipped += 1
            for v in d.get("vulns") or []:
                ids = [v.get("id")] + list(v.get("aliases") or [])
                hit = next((i for i in ids if i in active), None)
                if hit:
                    used.add(hit)
                else:
                    findings.append("%s %s==%s %s" % (path, d.get("name"), d.get("version"), v.get("id")))
    if not files:
        return error("no requirements*.txt at this commit; nothing was audited")
    if total_pins == 0:
        return error("no exact pins in %d requirements files; nothing was audited" % len(files))
    summary = "%d files, %d pins audited, %d loose specifiers not audited, %d skipped by pip-audit as unknown to " \
              "PyPI, %d advisories ignored" % (len(files), total_pins, total_unpinned, total_skipped, len(used))
    bad = ["vulnerable: " + f for f in findings] + problems
    if bad:
        return fail("%d problems: %s. %s" % (len(bad), "; ".join(bad), summary))
    return ok(summary + ("; " + "; ".join(notes) if notes else ""))
