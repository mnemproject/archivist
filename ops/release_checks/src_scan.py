"""src.scan: `ops/ship.py check --release` passes on exactly the commit being released.

A checkout of the commit is made under the scratch dir (`git clone --shared`: the objects stay in the repo, so a run
copies no object store; HEAD is then checked to be exactly the commit) and ship.py (the checklist's own copy, next to
this package; a dev file, so a shipped copy without it reports an error) runs on it with the private deny-word file
named by the environment (`MNEM_SHIP_DENY_FILE`, else the owner's default path under the check's HOME). Pass only on
exit 0, no FAIL line, a deny list that was USED, and the final line `OK`. Evidence: the commit, the count of FAIL
lines and the counts per CLASS (`deny word #5: 3`, `closure: 1`), never a path, a line or a word."""
import os
import re
import subprocess
import sys

from release_checks.core import error, fail, ok
from release_checks.src_deny import NO_SHIP, deny_path, ship_path

#: the scanner to run; None means ops/ship.py next to this package (`ship_path`). Tests point it at a fake.
SHIP_TOOL = None
TIMEOUT = 1800
_CLASSES = (("deny word #", re.compile(r"deny word #(\d+)")), ("NEW SHIP FILE", re.compile(r"NEW SHIP FILE")),
            ("unclassified", re.compile(r"unclassified")), ("closure", re.compile(r"closure:")),
            ("secret", re.compile(r"secret|private key|token|credential", re.I)),
            ("email-address", re.compile(r"email-address")), ("home-path", re.compile(r"home folder|home-path")),
            ("corpus", re.compile(r"corpus")), ("licence", re.compile(r"licen[cs]e", re.I)),
            ("unreadable", re.compile(r"UNREADABLE|UNSCANNABLE|archive refused|unreadable")))


def classes(fails):
    """Counts per class of the FAIL lines. Only the MESSAGE is matched (`FAIL <path>: <message>`): a path such as
    `docs/secrets/x.md` or `licence-notes/` must not decide the class."""
    out = {}
    for ln in fails:
        key = "other"
        msg = ln[len("FAIL "):] if ln.startswith("FAIL ") else ln
        msg = msg.split(": ", 1)[1] if ": " in msg else ""
        for name, rx in _CLASSES:
            m = rx.search(msg)
            if m:
                key = name + (m.group(1) if name == "deny word #" else "")
                break
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


def run(ctx):
    tool = SHIP_TOOL or ship_path()
    if tool is None:
        return error(NO_SHIP)
    tree = os.path.join(ctx.scratch, "scan-tree")
    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    genv = {"PATH": os.environ.get("PATH", ""), "HOME": ctx.scratch, "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    try:
        for cmd in (git + ["clone", "-q", "--shared", "--no-checkout", ctx.root, tree],
                    git + ["-C", tree, "checkout", "-q", "--detach", ctx.commit]):
            p = subprocess.run(cmd, capture_output=True, text=True, env=genv, timeout=600)
            if p.returncode != 0:
                return error("the commit could not be checked out for the scan")
        head = subprocess.run(git + ["-C", tree, "rev-parse", "HEAD"], capture_output=True, text=True, env=genv,
                              timeout=60).stdout.strip()
        if head != ctx.commit:
            return error("the scan checkout is not the commit being released")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": ctx.scratch, "PYTHONDONTWRITEBYTECODE": "1",
               "MNEM_SHIP_DENY_FILE": deny_path(ctx.env)}
        p = subprocess.run([sys.executable, "-I", tool, "check", "--release", "--root", tree],
                           capture_output=True, text=True, env=env, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        return error("the scan could not run (%s)" % type(e).__name__)
    lines = [ln.rstrip() for ln in ((p.stdout or "") + "\n" + (p.stderr or "")).splitlines() if ln.strip()]
    fails = [ln for ln in lines if ln.startswith("FAIL ")]
    used = any(ln.startswith("private deny list: used") for ln in lines)
    credit = next((ln[len("credit lines: "):] for ln in lines if ln.startswith("credit lines: ")), None)
    where = "ship.py check --release at %s" % ctx.commit[:12]
    if p.returncode == 0 and not fails and used and lines and lines[-1] == "OK":
        return ok("%s: OK, deny list used%s" % (where, ", credit lines " + credit if credit else ""))
    if p.returncode == 0 and not fails and not used:
        return fail("%s ran without the deny list" % where)
    if fails or p.returncode == 1:
        return fail("%s: %d FAIL line(s) by class: %s" % (where, len(fails), classes(fails)))
    return error("%s exited %s without a verdict" % (where, p.returncode))
