#!/usr/bin/env python3
"""ops/report-issue.py — file a user-experience issue on the PUBLIC archivist repo, scrubbed first.

The loop it starts: a person hits a problem → an issue on https://github.com/mnemproject/archivist (the public
nightly snapshot of what ships) → triage → a fix PR → the nightly ships it. It is the archivist's counterpart of
the Reading Room's `readingroom issue` (readingroom/issue.py in mnem-reading-room).

    ops/report-issue.py --kind bug --title "…" [--body-file F|-] [--print | --open | --submit [--yes]]

    --print   (default) print the title, the body and a prefilled new-issue link; sends nothing
    --open    the same, then open the link in the browser; the PERSON submits it on GitHub
    --submit  file it with the person's OWN `gh` (`gh issue create`), only after a y/N confirmation that shows
              the exact text, and only when `gh auth status` says they are signed in. A non-interactive run
              (no TTY) is refused unless `--yes` is given.

HARD RULES, each pinned by tests/test_report_issue.py:
- Everything that can leave the machine (the title, the person's text, the diagnostics, the link) goes through
  `scrub` first, and the full scrubbed text is printed BEFORE any action.
- It targets `mnemproject/archivist` only. `--repo` may name another repo only when `gh repo view --json
  visibility` says it is PUBLIC; the private dev repo is refused by name (after `normalize_repo`: any URL
  prefix, trailing `/`, `.` or `.git` removed), whatever gh says.
- The scrub FAILS CLOSED: without the BIP39 word list no text is produced or sent. Its recovery-phrase rule
  runs before every other rule.
- It reads no key, seed, keyring, seat or vault FILE. From the vault it reads only the deployment folder NAMES
  (so it can scrub them); from $ARANN_HOME only each deployment's arann.yaml service list, arann-state.json's
  `up`, upgrade/update-check.json, the chain spec's name, and gcp/placement.json's names.
- The prefilled link stays under URL_CAP characters (the body is cut and says so; the full text is printed).

SCRUBBED / NOT CAUGHT: see services/content/content/issue_scrub.py, the ONE scrub this tool shares with the
Reading Room's `readingroom issue` (its docstring lists every rule, in order, and what is not caught). It also
supplies `gh_env()`: every gh call here runs without GH_TOKEN, GITHUB_TOKEN, the enterprise tokens, GH_HOST,
GH_REPO, or an inherited GH_CONFIG_DIR / XDG_CONFIG_HOME (GH_CONFIG_DIR is pinned to the passwd home's ~/.config/gh),
names the repo as `github.com/OWNER/NAME`, and the confirmation names the signed-in account (`gh api user`), so an
issue is always filed by the person's own login.

Stdlib only (the shared scrub is loaded by path); runs on Python 3.9+.
"""
from __future__ import annotations

import argparse
import functools
import getpass
import importlib.util
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent

#: The one repo issues go to: public, issues on, the nightly snapshot of what ships.
REPO = "mnemproject/archivist"
#: Never sent there, whatever `--repo` or gh says: the private development repo.
PRIVATE_REPOS = frozenset({"mnemproject/mnem-archivist"})

KINDS = ("bug", "feature", "question")
#: `--kind` → the repo's label (silently dropped by GitHub when the person cannot label; never passed to gh)
LABELS = {"bug": "bug", "feature": "enhancement", "question": "question"}

#: The Reading Room's cap: some links get cut near 2000 characters on the way.
URL_CAP = 2000
TRUNCATED = "\n\n…(cut to fit the link: paste the full text printed above)"

#: The ONE scrub shared with the Reading Room's `readingroom issue` (services/content/content/issue_scrub.py:
#: rules, order, what is and is not caught). Loaded by path, so this stays a stdlib-only script.
_SCRUB_FILE = ROOT / "services" / "content" / "content" / "issue_scrub.py"


def _load_scrub():
    spec = importlib.util.spec_from_file_location("_mnem_issue_scrub", _SCRUB_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


S = _load_scrub()
BIP39_FILE = S.BIP39_FILE
MIN_NAME, GENERIC_NAMES = S.MIN_NAME, S.GENERIC_NAMES

REMINDER = ("Nothing was sent. Review it, remove anything private that is left, then submit it yourself on "
            "GitHub (or run again with --submit to file it with your own gh).")

BODY_TEMPLATES = {
    "bug": "### What happened\n\n<what you did, and what went wrong>\n\n### What you expected\n\n<…>\n\n"
           "### Steps to reproduce\n\n1. …\n",
    "feature": "### What you want to do\n\n<…>\n\n### Why\n\n<the problem it solves>\n",
    "question": "### Your question\n\n<…>\n\n### What you tried\n\n<…>\n",
}


#: A step refused, with the reason (exit 2). The SAME class as the shared scrub's refusal (no word list), so one
#: `except Refused` catches both.
Refused = S.Refused


# ── scrub ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _bip39() -> frozenset:
    """The 2048 BIP39 words. FAILS CLOSED (Refused)."""
    return S.bip39_words(BIP39_FILE)


def scrub(text: str, names: Iterable[str] = ()) -> Tuple[str, Dict[str, int]]:
    """The shared scrub (issue_scrub.scrub), with this machine's names. Raises Refused without the word list."""
    return S.scrub(text, names, words=_bip39())


# ── the names to scrub, from this machine ─────────────────────────────────────────────────────────────────────

def arann_home() -> Path:
    return Path(os.environ.get("ARANN_HOME") or Path.home() / ".mnem-archivist").expanduser()


def vault_home() -> Path:
    return Path(os.environ.get("MNEM_OPERATOR_VAULT") or Path.home() / ".mnem-vault").expanduser()


def arann_deployments(home: Optional[Path] = None) -> List[Path]:
    """Each $ARANN_HOME/<dep>/arann folder that holds an arann.yaml (AGENTS.md's definition of one)."""
    home = home or arann_home()
    try:
        return sorted(p / "arann" for p in home.iterdir()
                      if not p.name.startswith(("_", ".")) and (p / "arann" / "arann.yaml").is_file())
    except OSError:
        return []


def _hygiene_names() -> List[str]:
    """The backstop list of real deployment / chain / project names in ops/check-skill-names.sh."""
    try:
        m = re.search(r"^NAMES='([^']*)'", (ROOT / "ops" / "check-skill-names.sh").read_text(), re.M)  # ship-closure: optional (the public copy has no such file: the scrub then lacks this backstop)
    except OSError:
        return []
    return [n for n in (m.group(1).split("|") if m else []) if n]


def _chain_names(data: Path) -> List[str]:
    """The chain spec's `name` and `id` (its first 4 KB only: the spec carries the genesis code after them)."""
    try:
        with open(data / "chain" / "spec.raw.json", "rb") as fh:
            head = fh.read(4096).decode("utf-8", "replace")
    except OSError:
        return []
    return re.findall(r'"(?:name|id|protocolId)"\s*:\s*"([^"]{1,80})"', head)


def _placement_names(data: Path) -> List[str]:
    try:
        p = json.loads((data / "gcp" / "placement.json").read_text())
    except (OSError, ValueError):
        return []
    out = [str(p[k]) for k in ("project", "content_bucket", "deployment") if isinstance(p, dict)
           and isinstance(p.get(k), str)]
    if isinstance(p, dict) and isinstance(p.get("index_url"), str):
        host = urllib.parse.urlparse(p["index_url"]).hostname
        if host:
            out.append(host)
    return out


def local_names() -> List[str]:
    """Deployment, tenant and chain names this machine knows, to scrub as words. Names that are ordinary words
    (a BIP39 word, or GENERIC_NAMES) or shorter than MIN_NAME are left out: removing them would eat prose."""
    found = list(_hygiene_names())
    for data in arann_deployments():
        found.append(data.parent.name)
        found += _chain_names(data) + _placement_names(data)
    try:
        found += [p.name for p in (vault_home() / "deployments").iterdir() if p.is_dir()]
    except OSError:
        pass
    return S.usable_names(found, _bip39())


# ── diagnostics ───────────────────────────────────────────────────────────────────────────────────────────────

def _archivist_version() -> str:
    try:
        spec = importlib.util.spec_from_file_location("_mnem_version", ROOT / "ops" / "version.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cur = mod.current(ROOT)
        return f"{cur['version']} ({str(cur['commit'])[:12]}{', modified' if cur.get('dirty') else ''})"
    except (Exception, SystemExit):  # noqa: BLE001
        return "unknown"


def _core_pin() -> str:
    try:
        m = re.search(r"^mnem-core==(\S+)", (ROOT / "services" / "_wheels" / "mnem-core.txt").read_text(), re.M)
    except OSError:
        return "unknown"
    return m.group(1) if m else "unknown"


def _os() -> str:
    mac = platform.mac_ver()[0]
    if mac:
        return f"macOS {mac} ({platform.machine()})"
    return f"{platform.system()} {platform.release()} ({platform.machine()})"


def _services(data: Path) -> str:
    try:
        raw = (data / "arann.yaml").read_text()
    except OSError:
        return "unreadable"
    names = re.findall(r"^\s*- name:\s*([A-Za-z0-9_.\-]+)\s*$", raw.split("\n  exports:")[0], re.M)
    try:
        up = json.loads((data / "arann-state.json").read_text()).get("up")
    except (OSError, ValueError, AttributeError):
        up = None
    state = {True: "up", False: "down"}.get(up, "state unknown")
    return f"{state}; services: {', '.join(names) if names else 'none listed'}"


def _update_check(data: Path) -> Optional[str]:
    try:
        b = json.loads((data / "upgrade" / "update-check.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(b, dict):
        return None
    parts = [f"checked {b.get('checked_at', '?')}", f"current {b.get('current', '?')}",
             f"latest {b.get('latest', '?')}", f"update available: {'yes' if b.get('available') else 'no'}"]
    for k in ("fetch_error", "error"):
        if b.get(k):
            parts.append(f"{k.replace('_', ' ')}: {str(b[k])[:200]}")
    return "; ".join(parts)


def diagnostics() -> str:
    """Versions, the OS, and what arann runs here, one fact per line. Deployments are numbered, never named.
    The caller scrubs it (compose → scrub)."""
    lines = [
        f"Archivist: {_archivist_version()}",
        f"mnem-core pin: {_core_pin()}",
        f"Python: {platform.python_version()} ({platform.python_implementation()})",
        f"OS: {_os()}",
    ]
    deps = arann_deployments()
    lines.append(f"arann deployments here: {len(deps)}")
    for i, data in enumerate(deps, 1):
        lines.append(f"  deployment {i}: {_services(data)}")
        chk = _update_check(data)
        lines.append(f"  deployment {i} last update check: {chk or 'none recorded'}")
    return "\n".join(lines)


# ── compose, link ─────────────────────────────────────────────────────────────────────────────────────────────

def compose(kind: str, title: str, text: str, diag: str, names: Iterable[str] = ()) -> Tuple[str, str, Dict]:
    """The scrubbed (title, body, counts) — exactly what is shown and exactly what is sent."""
    if kind not in KINDS:
        raise Refused(f"--kind must be one of {', '.join(KINDS)}")
    if not title.strip():
        raise Refused("a title is needed")
    body = (f"**Kind:** {kind}\n\n{text.strip()}\n\n### Diagnostics\n\n```\n{diag.strip()}\n```\n\n"
            "_Filed with `ops/report-issue.py`, which scrubs personal and key-shaped text first._\n")
    names = list(names)
    t, c1 = scrub(title.strip(), names)
    b, c2 = scrub(body, names)
    counts = dict(c1)
    for k, v in c2.items():
        counts[k] = counts.get(k, 0) + v
    return t, b, counts


def issue_url(repo: str, kind: str, title: str, body: str, *, cap: int = URL_CAP) -> Tuple[str, bool]:
    """The prefilled new-issue link and whether the body had to be cut to keep it under `cap`."""
    base = f"https://github.com/{repo}/issues/new?"

    def build(b: Optional[str]) -> str:
        q = [("title", title), ("labels", LABELS[kind])]
        if b is not None:
            q.append(("body", b))
        return base + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)

    url = build(body)
    if len(url) < cap:
        return url, False
    keep = len(body)
    while keep > 0:
        keep = keep // 2 if len(url) > 2 * cap else keep - 32
        url = build(body[:max(keep, 0)] + TRUNCATED)
        if len(url) < cap:
            return url, True
    return build(None), True          # a title alone too long for the cap: the form opens with no body


# ── gh ────────────────────────────────────────────────────────────────────────────────────────────────────────

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-]{0,38}/[A-Za-z0-9._\-]{1,100}$")


def _gh(run: Callable, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    try:
        # never as another account, on another host or for another repo: see issue_scrub.gh_env
        return run(["gh", *args], capture_output=True, text=True, timeout=timeout, env=S.gh_env())
    except FileNotFoundError:
        raise Refused("the GitHub CLI `gh` is not installed: use --print or --open and submit it on GitHub")
    except subprocess.TimeoutExpired:
        raise Refused(f"`gh {' '.join(args[:2])}` did not answer in time")


def normalize_repo(repo: str) -> str:
    """OWNER/NAME as gh resolves it: no URL prefix, no trailing `/`, `.` or `.git` (gh and GitHub accept those
    spellings for the same repo, so the by-name refusal must too)."""
    r = repo.strip()
    for prefix in ("https://github.com/", "http://github.com/", "github.com/", "git@github.com:"):
        if r.lower().startswith(prefix):
            r = r[len(prefix):]
    while True:
        before = r
        r = r.strip().rstrip("/.")
        if r.lower().endswith(".git"):
            r = r[:-4]
        if r == before:
            return r


def check_public(repo: str, run: Callable) -> None:
    """Refuse unless gh says `repo` (already normalized) is PUBLIC. The private dev repo is refused by name
    first."""
    if not _REPO_RE.match(repo):
        raise Refused(f"--repo must be OWNER/NAME, not {repo!r}")
    if repo.lower() in PRIVATE_REPOS:
        raise Refused(f"{repo} is the private development repo: issues from users go to {REPO}")
    r = _gh(run, "repo", "view", f"github.com/{repo}", "--json", "visibility")
    vis = None
    if r.returncode == 0:
        try:
            vis = json.loads(r.stdout or "{}").get("visibility")
        except (ValueError, AttributeError):
            vis = None
    if vis != "PUBLIC":
        raise Refused(f"{repo} is not a public repo (gh says: {vis or (r.stderr or r.stdout or '').strip()[:200]}); "
                      "issues are only filed on a public repo")


def signed_in(run: Callable) -> bool:
    """`gh auth status` exits 0 only when signed in to github.com with a working token."""
    return _gh(run, "auth", "status", "--hostname", "github.com").returncode == 0


def submit(repo: str, title: str, body: str, run: Callable) -> str:
    """`gh issue create` with exactly this title and body (through a file, so nothing is re-quoted). The new
    issue's URL."""
    fd, path = tempfile.mkstemp(prefix="report-issue-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        r = _gh(run, "issue", "create", "--repo", f"github.com/{repo}", "--title", title, "--body-file", path,
                timeout=120)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if r.returncode != 0:
        raise RuntimeError(f"gh issue create failed: {(r.stderr or r.stdout or '').strip()[:500]}")
    urls = re.findall(r"https://github\.com/\S+/issues/\d+", r.stdout or "")
    return urls[-1] if urls else (r.stdout or "").strip()


# ── main ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _show(out, repo: str, title: str, body: str, counts: Dict[str, int]) -> None:
    rule = "─" * 72
    # the body EXACTLY as it is sent (compose ends it with a newline): nothing stripped, nothing added
    print(f"Repo:  {repo} (public)\nTitle: {title}\n{rule}\n{body}{rule}", file=out)
    if counts:
        print("Scrubbed: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())), file=out)
    else:
        print("Scrubbed: nothing needed removing", file=out)


def main(argv: Optional[List[str]] = None, *, run: Callable = subprocess.run, stdin=None, out=None,
         opener: Callable = webbrowser.open, diag: Optional[str] = None,
         names: Optional[List[str]] = None) -> int:
    stdin = stdin if stdin is not None else sys.stdin
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="ops/report-issue.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--kind", choices=KINDS, required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--body-file", help="the issue text (markdown); '-' reads stdin. Default: the kind's outline")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--print", dest="mode", action="store_const", const="print", help="(default) print it")
    mode.add_argument("--open", dest="mode", action="store_const", const="open", help="print it, open the link")
    mode.add_argument("--submit", dest="mode", action="store_const", const="submit",
                      help="file it with your own gh after a y/N confirmation")
    ap.add_argument("--yes", action="store_true", help="with --submit: the confirmation, for a run with no TTY")
    ap.add_argument("--repo", default=REPO, help=f"a PUBLIC repo other than {REPO} (checked with gh)")
    a = ap.parse_args(argv)
    a.mode = a.mode or "print"
    try:
        repo = normalize_repo(a.repo)
        if repo.lower() != REPO:
            check_public(repo, run)
        if a.body_file == "-":
            text = stdin.read()
        elif a.body_file:
            text = Path(a.body_file).read_text(encoding="utf-8")
        else:
            text = BODY_TEMPLATES[a.kind]
        title, body, counts = compose(a.kind, a.title, text, diagnostics() if diag is None else diag,
                                      local_names() if names is None else names)
        _show(out, repo, title, body, counts)

        if a.mode in ("print", "open"):
            url, cut = issue_url(repo, a.kind, title, body)
            print(f"\nOpen this link to file it on GitHub:\n\n{url}\n", file=out)
            if cut:
                print("The link carries only the start of the body: paste the full text above into the form.",
                      file=out)
            if a.mode == "open":
                opener(url)
            print(REMINDER, file=out)
            return 0

        # --submit: the person's own gh, signed in, after their yes
        interactive = bool(getattr(stdin, "isatty", lambda: False)()) and a.body_file != "-"
        if not interactive and not a.yes:
            raise Refused("not run interactively, so there is no one to confirm: pass --yes only on the "
                          "person's explicit word, or use --print / --open so they submit it")
        if not signed_in(run):
            raise Refused("gh is not signed in (`gh auth status`): the person signs in with `gh auth login`, "
                          "or use --print / --open")
        if repo.lower() == REPO:
            check_public(repo, run)
        login = S.gh_login(run)
        if not login:
            raise Refused("gh could not say which GitHub account is signed in (`gh api user`): nothing filed")
        print(f"\nSigned in to GitHub as: {login}", file=out)
        if not a.yes:
            print(f"File this issue on https://github.com/{repo} as {login}? [y/N] ", end="", file=out)
            out.flush()
            answer = (stdin.readline() or "").strip().lower()
            if answer not in ("y", "yes"):
                print("Not filed.", file=out)
                return 2
        url = submit(repo, title, body, run)
        print(f"\nFiled: {url}", file=out)
        return 0
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as e:
        print(f"failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
