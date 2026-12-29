"""Services: the console's face over arann's controller (docs/chain-console-plan.md, F5).

The console never starts a process itself. It calls the arann CLI, the way the Reading Room's Services view
does (`readingroom/arann.py`):

    arann status <deployment> --json    what runs, where, healthy or not (exit 0 = all up, 3 = not all up)
    arann logs <deployment> <service>   the last lines of one service's log
    arann up <deployment> --session|--resident
    arann down <deployment>
    arann keep <deployment> on|off|status --json   keep-healthy: an `arann up --resident` timer (F5b)
    arann tool <deployment> run|status              the toolbox's reads behind /api/pending
    arann pause|resume <deployment> --target gcp --plan --json   what Pause / Start of the cloud side would do
    arann pause|resume <deployment> --target gcp --yes --expect <fp>   do it, after the person confirmed the sheet

WHICH ARANN RUNS is the console's own setting, never something a record on disk says:

    $MNEM_ARANN                       when set
    <this repo>/arann/arann           the wrapper beside the console, when it exists
    `arann` on PATH                   otherwise

A deployment is shown when `$ARANN_HOME/<name>/arann/arann.yaml` exists (ARANN_HOME defaults to the same
~/.mnem-archivist the console reads). Its name must pass arann's own rule before it is put in any argv.

`up` and `down` can take minutes (the controller waits for each health probe), so they run as a background
job, one per deployment; the page shows the job and re-reads the status.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

#: arann's own name rule (services/arann/arann/manifest.py `_NAME` / valid_deployment)
DEPLOYMENT = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
SERVICE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
#: what `arann node join` takes from the form (it checks again with its own rules)
_URL = re.compile(r"^(wss?|https?)://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/%\-]*)?$")
_MULTIADDR = re.compile(r"^/(ip4|ip6|dns|dns4|dns6)/[A-Za-z0-9.\-:]+/tcp/\d{1,5}(/p2p/[1-9A-HJ-NP-Za-km-z]{20,80})?$")
STATUS_TIMEOUT = 30.0
#: the helper waits up to 180 s for the console lock and runs admin for up to 120 s (arann/console.py set_password)
HELPER_TIMEOUT = 420.0
LOGS_TIMEOUT = 15.0
JOB_TIMEOUT = 20 * 60.0
STATUS_TTL = 10.0
LOG_LINES = 200
#: what a job keeps of arann's output: enough to see why it stopped, never a whole log
KEEP = 4000
#: `arann status --json` reports the BACKEND; the mode it ran in is session or resident
MODE_OF = {"session": "session", "launchd": "resident", "systemd": "resident"}
MODES = {"session": "--session", "resident": "--resident"}


#: the local custodian console's services (arann/console.py SERVICES) and what an owner's email looks like
CONSOLE_SERVICES = ("console-auth", "console-hand", "console-session", "console")
OWNER_EMAIL = re.compile(r"^[^@\s,<>\"']{1,100}@[^@\s,<>\"']{1,100}\.[^@\s,<>\"']{1,100}$")
_LOCAL_URL = re.compile(r"^http://127\.0\.0\.1:\d{2,5}$")


def _local_url(v) -> Optional[str]:
    """The console's address, only when it is a loopback one (a record that says otherwise is not linked)."""
    return v if isinstance(v, str) and _LOCAL_URL.match(v) else None


#: arann's own list of coding agents' environment markers (arann/console.py AGENT_MARKERS, AGENT_PREFIXES): the helper
#: refuses to run with one set, and the wallet-gated UI path strips them (an agent that started this page is not the
#: person who signed in with a wallet)
AGENT_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CURSOR_AGENT", "CURSOR_TRACE_ID", "AIDER_MODEL",
                 "GEMINI_CLI", "OPENCODE")


def _without_agent_markers(env: dict) -> dict:
    return {k: v for k, v in env.items()
            if k not in AGENT_MARKERS and not (k.startswith("CODEX_") and k != "CODEX_HOME")}


def new_password() -> str:
    """A one-time console password: 20 characters from an alphabet with no look-alikes (as arann's does)."""
    import secrets
    return "".join(secrets.choice("abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(20))


class ServicesError(Exception):
    """Something arann refused or could not do; the message is safe to show."""


def arann_bin(env: Optional[dict] = None, repo_root: Optional[str] = None,
              which: Callable[[str], Optional[str]] = shutil.which) -> Optional[str]:
    env = os.environ if env is None else env
    if env.get("MNEM_ARANN"):
        return env["MNEM_ARANN"]
    if repo_root:
        wrapper = os.path.join(repo_root, "arann", "arann")
        if os.path.isfile(wrapper) and os.access(wrapper, os.X_OK):
            return wrapper
    return which("arann")


def arann_home(archivist: str, env: Optional[dict] = None) -> str:
    env = os.environ if env is None else env
    return os.path.expanduser(env.get("ARANN_HOME") or archivist)


def local_deployments(home: str) -> list[str]:
    """Deployment names with an arann manifest here. Only a name check and an existence check: no file is read."""
    try:
        names = sorted(os.listdir(home))
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []
    return [n for n in names if DEPLOYMENT.match(n) and os.path.isfile(os.path.join(home, n, "arann", "arann.yaml"))]


@dataclass
class Job:
    deployment: str
    verb: str                    # "up" | "down"
    argv: list[str]
    started: float
    state: str = "running"       # running | done | partial | turn | failed
    exit: Optional[int] = None
    output: str = ""
    ended: Optional[float] = None
    subject: str = ""            # the service it is about, or "all" (the checklist's jobs)
    log: str = ""                # a file its output goes to while it runs ("" = kept in memory, shown at the end)
    timeout: float = 0.0         # seconds; 0 = JOB_TIMEOUT; NO_TIMEOUT = never killed


#: an upgrade is never killed halfway (it would leave its converge running with the job slot free); each gcloud
#: step it runs has its own time limit, and arann's upgrade lock refuses a second one while it runs
NO_TIMEOUT = -1.0
UPGRADE_TIMEOUT = NO_TIMEOUT


#: someone looking holds the lock for a moment: a start asks again for this long before it says "busy"
LOCK_TRIES, LOCK_WAIT = 10, 0.05


def _take_lock(path: str) -> int:
    """An open file holding an exclusive lock on `path`, or ServicesError when someone holds it. The command it is
    passed to inherits it, so it stays held until that ends, even when this server is gone."""
    import fcntl
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    for left in range(LOCK_TRIES, 0, -1):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if left > 1:
                time.sleep(LOCK_WAIT)
    os.close(fd)
    raise ServicesError("that deployment is already being worked on; wait for it to finish")


def _is_locked(path: str) -> bool:
    """Is a job holding it? Looked at with a shared lock, so any number of pages can look at once."""
    import fcntl
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def log_tail(path: str, keep: int = 0) -> str:
    """The end of a job's log, or "" when there is none."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - (keep or KEEP)))
            return f.read(keep or KEEP).decode("utf-8", "replace")
    except OSError:
        return ""


# ── a job's output, for a signed-in session ────────────────────────────────────────────────────────────

_KEYSCAN = Path(__file__).resolve().parents[3] / "arann" / "arann" / "keyscan.py"
SCAN = 64 * 1024                 # checked back this far, so recovery words cut in half by the shown tail are still seen
_KEY_LINE = re.compile(r"""(?i)(?<!set-)(?<!update-)(?:secret|seed|mnemonic|password|passwd|passphrase|token|
                           credential)s?["']?\s*[:=]\s*["']?[^\s"']{6,}
                           # any key, but not where a secret is only named, as `SESSION_KEY=session-key:3` does
                           |keys?["']?\s*[:=]\s*["']?(?![\w-]+:(?:\d+|latest)\b)[^\s"']{6,}
                           |(?:password|passphrase)\b[^:=\n]{1,40}[:=]\s*\S{6,}
                           |(?:recovery|seed|secret)[ _-]+(?:words?|phrase)\b[^:=\n]{0,20}[:=]\s*\S
                           |--(?:password|token|secret|seed|key)\s+\S+|\bBearer\s+\S{12,}|\bya29\.\S+
                           |\bAIza[\w-]{20,}""", re.X)
_PRIVATE = re.compile(r"BEGIN [A-Z ]*PRIVATE KEY")


def _keyscan() -> Any:
    """arann's own key check (services/arann/arann/keyscan.py), loaded as a file: the arann package needs more."""
    name = "_mnem_console_keyscan"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _KEYSCAN)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {_KEYSCAN}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            del sys.modules[name]
            raise
    return sys.modules[name]


def shown_log(path: str) -> str:
    """The end of a job's log without anything that looks like a key."""
    return without_keys(log_tail(path, SCAN), where=f" It is in {path}")[-KEEP:]


def without_keys(text: str, *, where: str = "") -> str:
    """What a command printed, without anything that looks like a key. No command should print one: this is for the day
    one does. When it cannot be checked, it is not shown."""
    if not text:
        return ""
    try:
        found = bool(_PRIVATE.search(text)) or _keyscan().has_phrase(text)
    except Exception:  # noqa: BLE001 — a check that cannot run has not passed
        return f"This could not be checked for keys, so it is not shown here.{where}"
    if found:
        return f"This looks like it holds a key, so it is not shown here.{where}"
    lines = ["(a line that looks like it holds a key is not shown)" if _KEY_LINE.search(x) else x
             for x in text.split("\n")]
    return "\n".join(lines)



def _s(v, n: int = 200) -> str:
    return v[:n] if isinstance(v, str) else ""


def _clean_feed(raw: object) -> Optional[dict]:
    """The release feed half of the check (S4/S5): the release it names, whether it verified, and one row per service
    (what it runs, what the release runs, whether this page may move it on its own)."""
    if not isinstance(raw, dict):
        return None
    rows = []
    for s in raw.get("services") if isinstance(raw.get("services"), list) else []:
        if isinstance(s, dict) and SERVICE.match(_s(s.get("name"))):
            rows.append({"name": s["name"], "where": _s(s.get("where"), 20), "running": _s(s.get("running"), 20),
                         "target": _s(s.get("target"), 20), "previous": _s(s.get("previous"), 20) or None,
                         "basis": "service_install" if s.get("basis") == "service_install" else "installed.json",
                         "disagrees": s.get("disagrees") is True, "behind": s.get("behind") is True,
                         "movable": s.get("movable") is True})
    return {"url": _s(raw.get("url"), 300), "version": _s(raw.get("version"), 20) or None,
            "ok": raw.get("ok") is True, "signed": raw.get("signed") is True,
            "signature": _s(raw.get("signature"), 300), "error": _s(raw.get("error"), 300) or None,
            "records": _s(raw.get("records"), 200), "services": rows,
            "behind": [b for b in (raw.get("behind") if isinstance(raw.get("behind"), list) else [])
                       if isinstance(b, str) and SERVICE.match(b)]}


def _clean_chain_upgrade(raw: object) -> Optional[dict]:
    """The release's newer Metarium, reported as its own item: both commits, or nothing."""
    if not isinstance(raw, dict) or not all(re.fullmatch(r"[0-9a-f]{40}", _s(raw.get(k), 40)) for k in ("from", "to")):
        return None
    return {"title": "chain upgrade available", "from": raw["from"], "to": raw["to"], "release": _s(raw.get("release"), 20),
            "known_older": raw.get("known_older") is True, "note": _s(raw.get("note"), 300)}


def clean_update_check(raw: object) -> Optional[dict]:
    """<data>/upgrade/update-check.json (arann upgrade --check, U6), type-checked field by field: what the Updates
    page and the banner show. None when it is missing or not that record."""
    if not isinstance(raw, dict) or raw.get("schema") != "mnem-update-check/v1":
        return None
    rel = raw.get("release") if isinstance(raw.get("release"), dict) else None
    services = []
    for s in raw.get("services") if isinstance(raw.get("services"), list) else []:
        if isinstance(s, dict) and SERVICE.match(_s(s.get("name"))):
            services.append({"name": s["name"], "where": _s(s.get("where"), 20), "from": _s(s.get("from"), 20),
                             "to": _s(s.get("to"), 20), "action": _s(s.get("action"))})
    la = raw.get("last_auto") if isinstance(raw.get("last_auto"), dict) else None
    strs = lambda v, n: [_s(x, n) for x in v if isinstance(x, str)] if isinstance(v, list) else []  # noqa: E731
    return {
        "checked_at": _s(raw.get("checked_at"), 40), "fetch_error": _s(raw.get("fetch_error"), 300) or None,
        "error": _s(raw.get("error"), 300) or None,
        "plan_id": raw["plan_id"] if isinstance(raw.get("plan_id"), str) and re.fullmatch(r"[0-9a-f]{16}",
                                                                                           raw["plan_id"]) else None,
        "current": _s(raw.get("current"), 20), "latest": _s(raw.get("latest"), 20),
        "code_moves": raw.get("code_moves") is True, "available": raw.get("available") is True,
        "behind": [b for b in strs(raw.get("behind"), 64) if SERVICE.match(b)],
        "release": None if rel is None else {
            "version": _s(rel.get("version"), 20), "tag": _s(rel.get("tag"), 40), "signed": rel.get("signed") is True,
            "signature": _s(rel.get("signature"), 300), "breaking": rel.get("breaking") is True,
            "chain_write": rel.get("chain_write") is True, "migrations": strs(rel.get("migrations"), 80),
            "releases": strs(rel.get("releases"), 20)},
        "services": services,
        "notes": strs(raw.get("notes"), 300),
        "auto": "nightly" if raw.get("auto") == "nightly" else "off",
        "feed": _clean_feed(raw.get("feed")),
        "chain_upgrade": _clean_chain_upgrade(raw.get("chain_upgrade")),
        "last_auto": None if la is None else {"outcome": _s(la.get("outcome"), 20), "to": _s(la.get("to"), 20),
                                              "at": _s(la.get("at"), 40), "error": _s(la.get("error"), 300)},
    }


def _clean_status(raw: object) -> dict:
    """`arann status --json`, type-checked field by field: a malformed record is an error, never a broken page."""
    if not isinstance(raw, dict):
        raise ServicesError("arann status did not print a JSON record")
    if not isinstance(raw.get("services") or [], list):
        raise ServicesError("arann status printed a record whose services are not a list")
    svcs = []
    for s in raw.get("services") or []:
        if not isinstance(s, dict) or not isinstance(s.get("name"), str):
            continue
        svcs.append({"name": s["name"], "where": str(s.get("where") or ""),
                     "running": s.get("running") is True, "healthy": s.get("healthy") is True,
                     "state": str(s.get("state") or ""),
                     "ports": [p for p in (s.get("ports") or []) if isinstance(p, int) and not isinstance(p, bool)]})
    backend = raw.get("backend") if isinstance(raw.get("backend"), str) else None
    genesis = raw.get("genesis") if isinstance(raw.get("genesis"), str) else None
    return {"backend": backend, "mode": MODE_OF.get(backend or ""), "genesis": genesis.lower() if genesis else None,
            "founded": raw.get("founded") is True, "up": raw.get("up") is True, "services": svcs,
            # arann's own record says this is a node of someone else's chain (`arann node join`)
            "joined": raw.get("joined") is True,
            # the chain keeps every block and state: deleting it needs a verified backup (F2.2d)
            "archive_node": raw.get("archive_node") is not False,
            # the parts on Google Cloud (arann's placement record), checked field by field
            "gcp": _clean_gcp(raw.get("gcp")),
            # what the person must do for a part that cannot recover by itself (an expired gcloud sign-in)
            "hints": [h for h in (raw.get("hints") or []) if isinstance(h, str)][:10]
            if isinstance(raw.get("hints") or [], list) else []}


_GCP_CONSOLE = "https://console.cloud.google.com/"


def _int(v) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _clean_chain(raw: object) -> dict:
    """`arann chain nodes --json` (hybrid H1), field by field. Every name in it came off a chain or another machine, so
    it is clipped and shown as text, never trusted into markup; a figure a node did not give is None."""
    if not isinstance(raw, dict) or not isinstance(raw.get("nodes"), list):
        raise ServicesError("arann chain nodes did not print its JSON record (an arann from before hybrid H1?)")
    fin = raw.get("finality")
    out_fin = None
    if isinstance(fin, dict) and _int(fin.get("validators")) and _int(fin.get("needed")):
        out_fin = {"validators": fin["validators"], "needed": fin["needed"],
                   "can_be_away": _int(fin.get("can_be_away")) or 0, "line": _s(fin.get("line"), 120),
                   "warning": _s(fin.get("warning"), 400) or None,
                   "state": fin.get("state") if fin.get("state") in ("ok", "stalled", "syncing", "unknown") else "unknown"}
    vals = raw.get("validators")
    nodes = []
    for n in raw["nodes"][:30]:
        if not isinstance(n, dict):
            continue
        nodes.append({"where": _s(n.get("where"), 80), "name": _s(n.get("name"), 64),
                      "role": n.get("role") if n.get("role") in ("validator", "node") else None,
                      "best": _int(n.get("best")), "finalized": _int(n.get("finalized")),
                      "health": _s(n.get("health"), 120), "answering": n.get("answering") is True})
    return {"chain": _s(raw.get("chain"), 64), "best": _int(raw.get("best")), "finalized": _int(raw.get("finalized")),
            "syncing": raw.get("syncing") is True,
            "validators": [_s(v, 60) for v in vals[:50] if isinstance(v, str)] if isinstance(vals, list) else None,
            "finality": out_fin, "nodes": nodes}


def _clean_gcp(raw: object) -> Optional[dict]:
    """arann's `gcp` view, field by field: only https addresses, and console links only into Google's console."""
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("error"), str):
        return {"error": raw["error"][:300], "parts": []}
    s = lambda v: v if isinstance(v, str) else ""          # noqa: E731
    parts = []
    for p in raw.get("parts") or []:
        if not isinstance(p, dict) or not isinstance(p.get("part"), str):
            continue
        url, addr = s(p.get("console_url")), s(p.get("address"))
        parts.append({"part": p["part"], "kind": s(p.get("kind")), "resource": s(p.get("resource")),
                      "address": addr if addr.startswith("https://") else "",
                      "console_url": url if url.startswith(_GCP_CONSOLE) else ""})
    cc, bill = s(raw.get("custodian_console")), s(raw.get("billing_url"))
    pz = raw.get("paused")
    return {"project": s(raw.get("project")), "region": s(raw.get("region")), "parts": parts,
            "billing_url": bill if bill.startswith(_GCP_CONSOLE) else "",
            # the console PROBES this address: only the one shape a self-host console has (review of #1239)
            "custodian_console": cc if _CONSOLE_URL.fullmatch(cc) else "",
            # arann paused the cloud side on purpose (gcppause): {state, since}, or None
            "paused": ({"state": s(pz.get("state"))[:20], "since": s(pz.get("since"))[:30]}
                       if isinstance(pz, dict) else None),
            # the last plan's month: two numbers, or None
            "estimate": _clean_estimate(raw.get("estimate")),
            # paused, yet live again (started outside arann resume): only the parts this page knows how to name
            "drift": [d["part"] for d in (raw.get("drift") or [])[:8]
                      if isinstance(d, dict) and d.get("part") in DRIFT_PARTS],
            # why the project could not be compared with the record (short text; the page escapes it)
            "drift_unread": s(raw.get("drift_unread"))[:200],
            # what differs for the parts the page has no fixed words for, in arann's words (a service or connector name in it): text only, short, escaped by the page
            "drift_what": [s(d.get("what"))[:200] for d in (raw.get("drift") or [])[:8]
                           if isinstance(d, dict) and d.get("part") in DRIFT_PARTS[2:] and s(d.get("what"))]}


DRIFT_PARTS = ("chain", "index", "vm", "appengine", "run", "connector")


def _clean_estimate(raw: object) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e6  # noqa: E731
    if not num(raw.get("running_usd")) or not num(raw.get("paused_usd")):
        return None
    return {"running_usd": float(raw["running_usd"]), "paused_usd": float(raw["paused_usd"]),
            "at": str(raw.get("at") or "")[:30], "partial": raw.get("partial") is True}


_CONSOLE_URL = re.compile(r"https://console-dot-[a-z][a-z0-9-]{4,28}[a-z0-9]\.appspot\.com/")


class Arann:
    """The arann CLI, run as a subprocess. `run` is subprocess.run (tests pass a fake with the same contract)."""

    def __init__(self, bin_path: Optional[str], *, home: str, env: Optional[dict] = None,
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                 clock: Callable[[], float] = time.monotonic):
        self.bin, self.home, self.run, self.clock = bin_path, home, run, clock
        base = dict(os.environ if env is None else env)
        base["ARANN_HOME"] = home
        self.env = base
        self._status: dict[str, tuple[float, dict]] = {}
        self._keep: dict[str, tuple[float, Optional[bool]]] = {}
        self._chain: dict[str, tuple[float, dict]] = {}
        self._console: dict[str, tuple[float, Optional[dict]]] = {}
        self._arann_python: Optional[str] = None
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return bool(self.bin)

    def _argv(self, *args: str) -> list[str]:
        if not self.bin:
            raise ServicesError("arann is not set up on this machine (no $MNEM_ARANN, no arann/arann, none on PATH)")
        return [self.bin, *args]

    @staticmethod
    def check(deployment: str, service: Optional[str] = None) -> None:
        if not DEPLOYMENT.match(deployment or ""):
            raise ServicesError(f"{deployment!r} is not an arann deployment name")
        if service is not None and not SERVICE.match(service or ""):
            raise ServicesError(f"{service!r} is not a service name")

    def status(self, deployment: str, *, refresh: bool = False) -> dict:
        self.check(deployment)
        now = self.clock()
        with self._lock:
            hit = self._status.get(deployment)
        if hit and not refresh and now - hit[0] < STATUS_TTL:
            return hit[1]
        try:
            r = self.run(self._argv("status", deployment, "--json"), env=self.env, capture_output=True,
                         text=True, timeout=STATUS_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ServicesError(f"arann status {deployment} did not answer within {int(STATUS_TIMEOUT)} s") from None
        except OSError as e:
            raise ServicesError(f"arann could not be run ({type(e).__name__})") from None
        if r.returncode not in (0, 3):           # 0 = all up, 3 = not all up; anything else is a refusal
            why = (r.stderr or r.stdout or "").strip().splitlines()
            raise ServicesError(f"arann status {deployment}: {(why[-1] if why else 'exit ' + str(r.returncode))[:300]}")
        try:
            rec = _clean_status(json.loads(r.stdout or ""))
        except ValueError:
            raise ServicesError("arann status did not print its JSON record (an arann from before A6?)") from None
        with self._lock:
            self._status[deployment] = (now, rec)
        return rec

    CHAIN_TIMEOUT = 25.0
    CHAIN_FAIL_TTL = 60.0          # a failure (even a timeout) is remembered this long, so a down chain slows one load

    def chain_nodes(self, deployment: str, *, refresh: bool = False) -> dict:
        """`arann chain nodes <dep> --json`: every node of the chain this arann can see, and what finality needs. It
        reads only; nothing is signed or started. A chain that does not answer is a ServicesError saying so."""
        self.check(deployment)
        now = self.clock()
        with self._lock:
            hit = self._chain.get(deployment)
        if hit and not refresh and now - hit[0] < (STATUS_TTL if hit[1] is not None and "err" not in hit[1]
                                                   else self.CHAIN_FAIL_TTL):
            if "err" in hit[1]:
                raise ServicesError(hit[1]["err"])
            return hit[1]
        try:
            rec = self._read_chain(deployment)
        except ServicesError as ex:
            with self._lock:
                self._chain[deployment] = (now, {"err": str(ex)})   # a down chain is not asked again for a minute
            raise
        with self._lock:
            self._chain[deployment] = (now, rec)
        return rec

    def _read_chain(self, deployment: str) -> dict:
        try:
            r = self.run(self._argv("chain", "nodes", deployment, "--json"), env=self.env, capture_output=True,
                         text=True, timeout=self.CHAIN_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ServicesError(f"reading {deployment}'s chain took longer than {int(self.CHAIN_TIMEOUT)} s") from None
        except OSError as e:
            raise ServicesError(f"arann could not be run ({type(e).__name__})") from None
        if r.returncode != 0:
            why = (r.stderr or r.stdout or "").strip().splitlines()
            raise ServicesError((why[-1] if why else f"arann chain nodes: exit {r.returncode}")[:300])
        try:
            return _clean_chain(json.loads(r.stdout or ""))
        except ValueError:
            raise ServicesError("arann chain nodes did not print its JSON record") from None

    def logs(self, deployment: str, service: str, lines: int = LOG_LINES) -> str:
        self.check(deployment, service)
        try:
            r = self.run(self._argv("logs", deployment, service, "-n", str(int(lines))), env=self.env,
                         capture_output=True, text=True, timeout=LOGS_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ServicesError("arann logs did not answer in time") from None
        except OSError as e:
            raise ServicesError(f"arann could not be run ({type(e).__name__})") from None
        if r.returncode != 0:
            why = (r.stderr or "").strip().splitlines()
            raise ServicesError((why[-1] if why else f"arann logs: exit {r.returncode}")[:300])
        return r.stdout or ""

    def keep_status(self, deployment: str, *, refresh: bool = False) -> Optional[bool]:
        """Is keep-healthy on? None when this arann cannot say (one from before F5b, or it failed)."""
        self.check(deployment)
        now = self.clock()
        with self._lock:
            hit = self._keep.get(deployment)
        if hit and not refresh and now - hit[0] < STATUS_TTL:
            return hit[1]
        try:
            r = self.run(self._argv("keep", deployment, "status", "--json"), env=self.env, capture_output=True,
                         text=True, timeout=STATUS_TIMEOUT)
            raw = json.loads(r.stdout or "") if r.returncode == 0 else None
            on = raw.get("on") if isinstance(raw, dict) and isinstance(raw.get("on"), bool) else None
        except (subprocess.TimeoutExpired, OSError, ValueError):
            on = None
        with self._lock:
            self._keep[deployment] = (now, on)
        return on

    # ── the local custodian console (S4c part 2, S4d) ────────────────────────────────────────────────

    def console_card(self, deployment: str, *, status: Optional[dict] = None, refresh: bool = False) -> Optional[dict]:
        """What the Overview card shows of this archive's local custodian console: installed or not, up or down, the
        address, the owners' emails. None when this arann cannot say (an arann from before S4)."""
        self.check(deployment)
        now = self.clock()
        with self._lock:
            hit = self._console.get(deployment)
        if hit and not refresh and now - hit[0] < STATUS_TTL:
            return hit[1]
        card = None
        try:
            r = self.run(self._argv("console", deployment, "status", "--json"), env=self.env, capture_output=True,
                         text=True, timeout=STATUS_TIMEOUT)
            raw = json.loads(r.stdout or "") if r.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            card = {"installed": raw.get("installed") is True, "commit": _s(raw.get("commit"), 40),
                    "stale": _s(raw.get("stale"), 300) or None, "url": _local_url(raw.get("url")), "owners": [],
                    "can_reset": False, "why_no_reset": ""}
            if card["installed"]:
                card["owners"], card["can_reset"], card["why_no_reset"] = self._console_owners(deployment)
        with self._lock:                      # a failed look is remembered too (STATUS_TTL), so a hung arann is asked
            self._console[deployment] = (now, card)       # once per 10 s, not on every refresh
        return card

    @staticmethod
    def console_state(card: Optional[dict], status: Optional[dict]) -> str:
        """`not installed` | `up` | `down` | `degraded` | `unknown`, from the card and `arann status`'s service rows."""
        if card is None:
            return "unknown"
        if not card["installed"]:
            return "not installed"
        rows = [x for x in (status or {}).get("services") or [] if x["name"] in CONSOLE_SERVICES]
        if len({x["name"] for x in rows}) < len(CONSOLE_SERVICES):
            return "unknown"
        if all(x["running"] and x["healthy"] for x in rows):
            return "up"
        return "degraded" if any(x["running"] for x in rows) else "down"

    def _helper_python(self) -> Optional[str]:
        """The interpreter that can run arann's own modules: the one this console runs under, when it has arann."""
        if self._arann_python is not None:
            return self._arann_python or None
        import importlib.util
        py = sys.executable if importlib.util.find_spec("arann") else ""
        self._arann_python = py
        return py or None

    def _console_owners(self, deployment: str) -> tuple[list[str], bool, str]:
        """(owner emails, whether the one-time reset can run from this page, why not)."""
        py = self._helper_python()
        if not py:
            return [], False, ("this page runs without arann's own code: start it with arann's venv "
                               "(services/arann/.venv/bin/python ops/console.py serve)")
        try:
            r = self.run([py, "-I", "-m", "arann.console_ui", "owners", deployment], env=self.env,
                         capture_output=True, text=True, timeout=STATUS_TIMEOUT, cwd=self._neutral_cwd())
            raw = json.loads(r.stdout or "") if r.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError, ValueError):
            raw = None
        if not isinstance(raw, dict):
            return [], False, ("arann's helper could not read the owners (it failed to run: is this page started "
                               "from the same arann checkout as the archive's? try `arann console <dep> status`)")
        owners = [x for x in raw.get("owners") or [] if isinstance(x, str) and OWNER_EMAIL.match(x)][:20]
        if not owners:
            return [], False, "no owner is recorded for this console: arann console <dep> install --owner you@example.org"
        return owners, True, ""

    @staticmethod
    def _neutral_cwd() -> str:
        return os.path.expanduser("~") if os.path.isdir(os.path.expanduser("~")) else os.sep

    def console_set_password(self, deployment: str, email: str, password: str) -> None:
        """Change an owner's console password to `password` (made by the caller, shown once). It travels on the
        helper's standard input only. Raises ServicesError with a message that never holds the password."""
        self.check(deployment)
        if not OWNER_EMAIL.match(email or ""):
            raise ServicesError("that is not an email address")
        py = self._helper_python()
        if not py:
            raise ServicesError("this page runs without arann's own code; start it with arann's venv")
        try:
            r = self.run([py, "-I", "-m", "arann.console_ui", "set-password", deployment, email],
                         env=_without_agent_markers(self.env), capture_output=True, text=True,
                         timeout=HELPER_TIMEOUT, input=password + "\n",
                         cwd=self._neutral_cwd())
        except subprocess.TimeoutExpired:
            raise ServicesError("the console's login service did not answer in time; the password may or may not "
                                "have changed: make another") from None
        except OSError as e:
            raise ServicesError(f"arann could not be run ({type(e).__name__})") from None
        if r.returncode != 0:
            why = [x for x in (r.stderr or "").strip().splitlines() if x.strip()]
            line = (why[-1] if why else f"exit {r.returncode}").replace(password, "…").replace(repr(password), "…")
            raise ServicesError(line[:300])

    def tool(self, deployment: str, action: str, name: str = "", *, params: Optional[dict] = None,
             timeout: float = 60.0) -> dict:
        """`arann tool <dep> run|status` (L2): the archive's toolbox, through arann, which holds its token. The
        console only reads through it (`/api/pending`); signing acts happen in the custodian console."""
        self.check(deployment)
        if action not in ("run", "status"):
            raise ServicesError(f"unknown toolbox action {action!r}")
        if name and not re.fullmatch(r"[a-z0-9_]{1,64}", name):
            raise ServicesError("not a tool or job id")
        argv = self._argv("tool", deployment, action, *([name] if name else []),
                          *(["--params", "-"] if action == "run" else []))
        stdin = json.dumps(params or {}) if action == "run" else ""
        try:
            r = self.run(argv, env=self.env, capture_output=True, text=True, timeout=timeout, input=stdin)
        except subprocess.TimeoutExpired:
            raise ServicesError(f"the toolbox did not answer within {int(timeout)} s") from None
        except OSError as e:
            raise ServicesError(f"arann could not be run ({type(e).__name__})") from None
        try:
            out = json.loads((r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else "{}")
        except ValueError:
            out = {}
        if r.returncode != 0:
            why = out.get("detail") or out.get("error") or ((r.stderr or "").strip().splitlines() or ["failed"])[-1]
            raise ServicesError(str(why)[:300])
        return out if isinstance(out, dict) else {}

    # ── updates (S6 U6) ──────────────────────────────────────────────────────────────────────────────

    def update_check(self, deployment: str) -> Optional[dict]:
        """What the last `arann upgrade <dep> --check` recorded (a file read; nothing is fetched here)."""
        self.check(deployment)
        d = os.path.join(self.home, deployment, "arann", "upgrade")
        try:
            with open(os.path.join(d, "update-check.json"), encoding="utf-8") as f:
                uc = clean_update_check(json.loads(f.read(1 << 20)))
        except (OSError, ValueError):
            return None
        if uc is not None:                 # the auto mode as it is NOW, not as the last check saw it
            uc["auto"] = self.auto_mode(deployment)
        return uc

    def auto_mode(self, deployment: str) -> str:
        """Do updates install by themselves ("nightly" or "off")? A file read."""
        self.check(deployment)
        try:
            with open(os.path.join(self.home, deployment, "arann", "upgrade", "auto-update.json"), encoding="utf-8") as f:
                return "nightly" if json.loads(f.read(4096)).get("mode") == "nightly" else "off"
        except (OSError, ValueError, AttributeError):
            return "off"

    def upgrade_argv(self, deployment: str, action: str, *, expect_plan: Optional[str] = None) -> list[str]:
        """`arann upgrade <dep> --check | --apply --yes --expect-plan <id> | --rollback --yes`. The sheet shows it
        before it runs; an apply carries the plan the sheet showed, and arann refuses if the plan has changed."""
        self.check(deployment)
        if action == "check":
            return self._argv("upgrade", deployment, "--check")
        if action == "apply":
            if not re.fullmatch(r"[0-9a-f]{16}", expect_plan or ""):
                raise ServicesError("the last check recorded no plan to apply; check again")
            return self._argv("upgrade", deployment, "--apply", "--yes", "--expect-plan", expect_plan)
        if action == "rollback":
            return self._argv("upgrade", deployment, "--rollback", "--yes")
        raise ServicesError("an update is checked, applied or rolled back")

    def service_upgrade_argv(self, deployment: str, service: str, action: str, *,
                             expect_version: Optional[str] = None) -> list[str]:
        """S5: `arann upgrade <dep> --service <svc> --yes --expect-version <v>` (this service to the verified release)
        or `... --service <svc> --rollback --yes` (back to what it ran)."""
        self.check(deployment)
        if not SERVICE.match(service or ""):
            raise ServicesError("not a service name")
        if action == "update":
            if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", expect_version or ""):
                raise ServicesError("the last check names no verified release; check again")
            return self._argv("upgrade", deployment, "--service", service, "--yes", "--expect-version", expect_version)
        if action == "rollback":
            return self._argv("upgrade", deployment, "--service", service, "--rollback", "--yes")
        raise ServicesError("a service is updated or rolled back")

    def node_join_argv(self, deployment: str, *, spec: str, rpc: str, bootnode: str, full: bool) -> list[str]:
        """`arann node join` (F2.2b): a node of someone else's chain. Each value is checked here before it is
        put in an argv; arann checks them again."""
        self.check(deployment)
        if not (os.path.isabs(spec) and spec.endswith(".json") and "\n" not in spec and os.path.isfile(spec)):
            raise ServicesError("the chainspec is an absolute path to a .json file on this machine")
        if not _URL.match(rpc or ""):
            raise ServicesError("their RPC is a ws://, wss://, http:// or https:// address")
        if not _MULTIADDR.match(bootnode or ""):
            raise ServicesError("the bootnode is a p2p address such as /dns/node.example/tcp/30333[/p2p/<peer id>]")
        return self._argv("node", "join", deployment, "--spec", spec, "--rpc", rpc, "--bootnode", bootnode,
                          *(["--full"] if full else []))

    def delete_argv(self, deployment: str) -> list[str]:
        """`arann delete <dep> --confirm <dep> --stop` (F2.2d): stop, then remove the data folder; never the vault."""
        self.check(deployment)
        return self._argv("delete", deployment, "--confirm", deployment, "--stop")

    def keep_argv(self, deployment: str, on: bool) -> list[str]:
        self.check(deployment)
        return self._argv("keep", deployment, "on" if on else "off")

    def up_argv(self, deployment: str, mode: str) -> list[str]:
        self.check(deployment)
        if mode not in MODES:
            raise ServicesError("choose how the services run: only for this session, or resident")
        return self._argv("up", deployment, MODES[mode])

    def door_argv(self, deployment: str, action: str) -> list[str]:
        self.check(deployment)
        if action not in ("open", "close"):
            raise ServicesError("the door is opened or closed")
        return self._argv("door", deployment, action)

    #: `--plan` reads the project with gcloud (a handful of reads): slower than status, never a change
    GCP_PLAN_TIMEOUT = 120.0
    _FP = re.compile(r"^[0-9a-f]{64}$")

    def gcp_plan(self, deployment: str, verb: str) -> dict:
        """`arann pause|resume <dep> --target gcp --plan --json`: what the cloud side's Pause or Start would do,
        checked field by field. It changes nothing."""
        self.check(deployment)
        if verb not in ("pause", "resume"):
            raise ServicesError("the cloud side is paused or started")
        try:
            r = self.run(self._argv(verb, deployment, "--target", "gcp", "--plan", "--json"), env=self.env,
                         capture_output=True, text=True, timeout=self.GCP_PLAN_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ServicesError(f"reading {deployment}'s cloud side took longer than "
                                f"{int(self.GCP_PLAN_TIMEOUT)} s") from None
        except OSError as e:
            raise ServicesError(f"arann could not be run ({type(e).__name__})") from None
        if r.returncode != 0:
            why = (r.stderr or r.stdout or "").strip().splitlines()
            raise ServicesError((why[-1] if why else f"arann {verb}: exit {r.returncode}")[:300])
        try:
            raw = json.loads(r.stdout or "")
        except ValueError:
            raise ServicesError(f"arann {verb} --plan did not print its JSON record (an arann from before the "
                                "cloud side's Pause?)") from None
        sheet = (raw.get("sheet") or {}).get(verb) if isinstance(raw, dict) else None
        fp = raw.get("fingerprint") if isinstance(raw, dict) else None
        if not isinstance(sheet, dict) or not isinstance(fp, str) or not self._FP.fullmatch(fp):
            raise ServicesError(f"arann {verb} --plan printed a record without its sheet or fingerprint")
        strs = lambda v: [str(x)[:600] for x in v][:40] if isinstance(v, list) else []  # noqa: E731
        usd = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e6 else None  # noqa: E731
        todo = strs(sheet.get("todo"))
        n = raw.get("validators")
        return {"lines": strs(sheet.get("lines")), "todo": todo, "fingerprint": fp,
                "project": str(raw.get("project") or "")[:40], "saves_usd": usd(raw.get("saves_usd")),
                "keeps_usd": usd(raw.get("keeps_usd")),
                "validators": n if isinstance(n, int) and not isinstance(n, bool) and 0 < n < 10_000 else None,
                "kinds": sorted({p["kind"] for p in raw.get("parts") or [] if isinstance(p, dict)
                                 and isinstance(p.get("kind"), str) and str(p.get("name")) in todo})
                if isinstance(raw.get("parts"), list) else []}

    def gcp_argv(self, deployment: str, verb: str, fingerprint: str) -> list[str]:
        self.check(deployment)
        if verb not in ("pause", "resume") or not self._FP.fullmatch(fingerprint or ""):
            raise ServicesError("not a cloud-side act this console knows")
        return self._argv(verb, deployment, "--target", "gcp", "--yes", "--expect", fingerprint)

    def down_argv(self, deployment: str) -> list[str]:
        self.check(deployment)
        return self._argv("down", deployment)

    # ── background jobs: one per deployment ─────────────────────────────────────────────────────────

    def job(self, deployment: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(deployment)

    def start_job(self, deployment: str, verb: str, argv: list[str],
                  on_end: Callable[[Job, str], None] = lambda j, outcome: None, *, timeout: float = 0.0,
                  subject: str = "", log: str = "") -> Job:
        """Run `argv` in a thread. Refused while this deployment already has a job running.

        With `log`, the output goes to that file instead of a pipe, so the work carries on when this server stops,
        and the job holds a lock beside it that a restarted server sees (`busy`)."""
        lock = _take_lock(log + ".lock") if log else None
        with self._lock:
            j = self._jobs.get(deployment)
            if j and j.state == "running":
                if lock is not None:
                    os.close(lock)
                raise ServicesError(f"{deployment} is already busy ({j.verb}); wait for it to finish")
            j = Job(deployment, verb, list(argv), self.clock(), timeout=timeout, subject=subject,
                    log=log)
            self._jobs[deployment] = j
        try:
            threading.Thread(target=self._work, args=(j, on_end, lock), daemon=True,
                             name=f"arann-{verb}-{deployment}").start()
        except RuntimeError as e:                 # no thread: the job never ran, so it must not stay "running"
            with self._lock:
                j.state, j.output, j.ended = "failed", f"could not start a thread ({e})", self.clock()
            if lock is not None:
                os.close(lock)
            raise ServicesError(f"{deployment}: the job could not start ({e})") from None
        return j

    def busy(self, deployment: str, log: str = "") -> bool:
        """Is something running for it: a job of this server, or one an earlier server started (its lock is held)?"""
        j = self.job(deployment)
        if j and j.state == "running":
            return True
        return bool(log) and _is_locked(log + ".lock")

    def working(self) -> bool:
        """Does this server have a job running, for any deployment?"""
        with self._lock:
            return any(j.state == "running" for j in self._jobs.values())

    def _run_logged(self, j: Job, limit: Optional[float], lock: Optional[int]) -> tuple[str, Optional[int]]:
        fd = os.open(j.log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("$ arann " + " ".join(j.argv[1:]) + "\n")
            f.flush()
            # its own session and its own hold on the lock: it carries on, and stays known, when this server stops
            code = self.run(j.argv, env=self.env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                            timeout=limit, start_new_session=True,
                            pass_fds=() if lock is None else (lock,)).returncode
        return log_tail(j.log), code

    def _work(self, j: Job, on_end: Callable[[Job, str], None], lock: Optional[int] = None) -> None:
        try:
            # its own session: Ctrl-C on the console must not reach an `arann up` halfway through starting
            limit = None if j.timeout < 0 else (j.timeout or JOB_TIMEOUT)
            if j.log:
                out, code = self._run_logged(j, limit, lock)
            else:
                r = self.run(j.argv, env=self.env, capture_output=True, text=True, timeout=limit,
                             start_new_session=True)
                out, code = (r.stdout or "") + (r.stderr or ""), r.returncode
        except subprocess.TimeoutExpired:
            out, code = f"arann {j.verb} did not finish within {int((j.timeout or JOB_TIMEOUT) // 60)} minutes", None
        except Exception as e:  # noqa: BLE001 — a job that cannot run is a failed job, never a dead thread
            out, code = f"arann could not be run ({type(e).__name__})", None
        # a logged job's output stays in its file: the pages that print `output` need no session (shown_log does)
        j.output, j.exit, j.ended = "" if j.log else out[-KEEP:], code, self.clock()
        # `arann up` exits 0 when only some services came up ("<dep> is partly up (…); waiting: …", printed by
        # arann/cli.py cmd_up, which carries a comment pointing back here): not "done"
        # exit 3 of a checklist job is not a failure: it stopped where the person has something to do
        outcome = "turn" if j.subject and code == 3 else "failed" if code != 0 else ("partial" if "partly up" in out else "done")
        # the act log's closing line FIRST, then the state the page shows: a page that says "done" never
        # sits beside a log that does not yet
        try:
            on_end(j, outcome)
        except Exception as e:  # noqa: BLE001 — a log that cannot be written must not leave the job "running"
            j.output = (j.output + f"\n(the act log could not be written: {type(e).__name__})")[-KEEP:]
            print(f"console: act log not written for {j.deployment} {j.verb}: {type(e).__name__}", file=sys.stderr)
        if lock is not None:
            os.close(lock)
        with self._lock:
            j.state = outcome
            self._status.pop(j.deployment, None)          # the next page reads fresh status
            self._keep.pop(j.deployment, None)
