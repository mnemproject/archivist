"""The custodian console on this machine (S4, docs/local-console-and-move-up-plan.md §2).

mnem cloud's own console runs here, over this archive, as four services of the deployment's manifest:
`console` (the web app and its pages), `console-auth` (email + password + authenticator), `console-session` (the
custodian session) and `console-hand` (the toolbox that holds the custodian key and the keyring). They are declared in
`local.yaml` as OPTIONAL services that stay off until `arann console install` turns them on.

WHERE THE CODE COMES FROM (§2.2, decision 5). Until mnem cloud publishes packages (#1237 B5), the console is a PINNED
mnem-cloud COMMIT: `arann adopt <dep> console <mnem-cloud checkout>` takes the checkout's HEAD (refusing a dirty tree),
exports that commit (`git archive`, never the working tree), builds one venv for the four services, installs the
archivist packages they import FROM THIS ARCHIVIST, and builds the web app's pages. The result is
`<tools>/console/<commit>/` with `console.json` naming the commit; the deployment points at it through
`<data>/console/current`.

SECRETS (§2.3) are owner-only files in `<data>/secrets/` and reach the services as `*_FILE` paths, never as values:
the auth pepper and the session secret (random), the hand's bearer token (random), and the custodian key (the
custodian's words from the operator vault seat the founding recorded). Sudo never goes into any of them: the hand asks
for sudo through its signing queue, which the person answers with `arann sign` (§2.4).

The secrets files are never printed. A login's one-time password or authenticator key is printed only at the person's
own terminal: their first login is made by `arann console <dep> user add <email>`, which they run themselves.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets as _secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import secretstore
from .manifest import REPO_ROOT

#: the manifest's console services, in start order (the web app last: it needs the other three)
SERVICES = ("console-auth", "console-hand", "console-session", "console")
#: the secrets `install` makes, by store name (each is an owner-only file in <data>/secrets/)
SECRETS = ("console-pepper", "console-session-secret", "console-hand-token", "console-session-token",
           "console-custodian-key", "console-owners")
#: the random ones, made once and kept: a re-install never changes a password pepper
RANDOM_SECRETS = ("console-pepper", "console-session-secret", "console-hand-token", "console-session-token")
#: what a build must have for the console's acts (S2g): the session's own queue behind its token, and a hand that saves
#: new keys into the archive's keyring under the one-writer lock
ACTS_MARKERS = (("services/custodian-session/src/custodian_session/local_tasks.py", "class TokenGate"),
                ("services/mnem-toolbox/src/mnem_toolbox/app.py", "MNEM_KEYRING_SAVE"))
#: the services that must run from that build, with this manifest, before an act is accepted
ACTS_SERVICES = ("console-hand", "console-session", "console")
#: the archivist packages the session and the hand import (the Dockerfiles install the same set)
ARCHIVIST_PACKAGES = ("physical", "bootstrap", "content", "mnembook", "index", "intake", "custodian-toolbox")
#: the mnem-cloud packages the four services are, installed after the archivist ones with --no-sources (their
#: tool.uv.sources point outside the export); `cloud_closure` adds every workspace package they depend on
CLOUD_PACKAGES = ("packages/contracts", "services/custodian-gateway", "services/chain-seating", "services/auth",
                  "services/web", "services/custodian-session", "services/mnem-toolbox")
SERVERS = ("uvicorn>=0.30",)
#: each service's runtime third-party libraries, as its deploy installs them (App Engine's requirements.txt, the
#: Cloud Run image's deploy/requirements.txt): the packages' own dependencies leave out the Google client libraries
#: (found live: auth imports google.cloud.datastore, which no pyproject declares)
RUNTIME_REQUIREMENTS = ("services/auth/requirements.txt", "services/web/requirements.txt",
                        "services/custodian-session/deploy/requirements.txt",
                        "services/mnem-toolbox/deploy/requirements.txt")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_BUILD = re.compile(r"^([0-9a-f]{40})-([0-9a-f]{16})$")
#: what a mnem-cloud commit must have for this arann to run it (S4a, mnem-cloud #471): secrets read from owner-only
#: files, and a hand with a signing queue behind a bearer token. An older commit would boot a hand with no token gate.
S4A_MARKERS = (("packages/contracts/src/mnem_contracts/secrets.py", "def read_secret_file"),
               ("services/mnem-toolbox/src/mnem_toolbox/app.py", "MNEM_SUDO_SIGNER"),
               ("services/mnem-toolbox/src/mnem_toolbox/app.py", "def _install_token_gate"))
_EMAIL = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")


def _unprintable(s: str) -> bool:
    """Any control, format (bidi overrides, zero-width), surrogate, private or unassigned character: text that can
    show as something other than what it is."""
    import unicodedata
    return any(unicodedata.category(c).startswith("C") for c in s)


#: joiners some scripts need inside a word (Persian ZWNJ, Indic conjuncts' ZWJ, emoji sequences) and the soft hyphen
_NAME_FORMAT_OK = frozenset("\u200c\u200d\u00ad")
#: "letters" that draw nothing (Hangul fillers, the braille blank): a name of only these is no name
_BLANK_LETTERS = frozenset("\u3164\u115f\u1160\uffa0\u2800")


def _unsafe_name(s: str) -> bool:
    """A name that can show as other than it is, or as more than one line: controls, surrogates, private use, line
    and paragraph separators, and format characters other than the joiners real names use (so bidi overrides and
    zero-width spaces are refused, while Persian, Sinhala or Devanagari names, and combining marks, pass)."""
    import unicodedata
    for c in s:
        cat = unicodedata.category(c)
        if cat in ("Cc", "Cs", "Co", "Cn", "Zl", "Zp") or (cat == "Cf" and c not in _NAME_FORMAT_OK):
            return True
    return not any(unicodedata.category(c)[0] in "LN" and c not in _BLANK_LETTERS for c in s)   # nothing visible


def _email(e: str) -> str:
    """The email, cleaned; refused if it is not one, starts with '-' (it would read as an option) or holds a control."""
    e = (e or "").strip().lower()
    if not _EMAIL.match(e) or e.startswith("-") or _unprintable(e):
        raise ConsoleError(f"{e!r} is not an email address")
    return e


class ConsoleError(RuntimeError):
    """A console step that cannot go on; the sentence says why and what to do."""


Run = Callable[..., subprocess.CompletedProcess]


#: git never asks for a password or passphrase here (a preflight must not hang on a prompt)
_GIT_QUIET = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"}   # (the person's own ssh setup is kept)


def _run(argv: Sequence[str], *, cwd: Optional[Path] = None, stdout=None, quiet: bool = False,
         timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """Run a step. `quiet`: git with no prompts and no stderr (a probe whose failure is the answer)."""
    env = None
    if quiet:                                            # never a prompt: no askpass, and ssh in batch mode (unless
        env = {**os.environ, **_GIT_QUIET}               # the person set their own GIT_SSH_COMMAND)
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    try:
        return subprocess.run(list(argv), cwd=str(cwd) if cwd else None, check=True, stdout=stdout, env=env,
                              stderr=subprocess.DEVNULL if quiet else None, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise subprocess.CalledProcessError(124, list(argv)) from None


# ---- adopt: a pinned mnem-cloud commit, built once per machine ---------------------------------------------

def checkout_commit(checkout: Path, *, run: Run = _run) -> str:
    """The checkout's HEAD commit, refusing a tree with changes: the console is a pinned commit, never a working tree."""
    if not (checkout / "services" / "web").is_dir() or not (checkout / "services" / "mnem-toolbox").is_dir():
        raise ConsoleError(f"{checkout} is not a mnem-cloud checkout (no services/web, services/mnem-toolbox)")
    head = run(["git", "-C", str(checkout), "rev-parse", "HEAD"], stdout=subprocess.PIPE).stdout
    commit = (head.decode() if isinstance(head, bytes) else str(head)).strip()
    if not _COMMIT.fullmatch(commit):
        raise ConsoleError(f"{checkout}: cannot read its commit")
    dirty = run(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=no"],
                stdout=subprocess.PIPE).stdout
    if (dirty.decode() if isinstance(dirty, bytes) else str(dirty)).strip():
        raise ConsoleError(f"{checkout} has uncommitted changes; the console is installed from a commit. Commit or "
                           f"stash them, or point at a clean checkout")
    return commit


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def cloud_closure(src: Path, roots: Sequence[str] = CLOUD_PACKAGES) -> list[str]:
    """`roots` plus every package of the exported workspace they depend on, as paths relative to `src`, in a stable
    order. With --no-sources uv looks a workspace dependency up in the registry, where it does not exist: each one
    must be named by path (found live: chain-seating needs packages/tenantctl)."""
    import tomllib
    members: dict[str, tuple[str, list[str]]] = {}
    for top in ("packages", "services"):
        for pp in sorted((src / top).glob("*/pyproject.toml")):
            try:
                proj = tomllib.loads(pp.read_text()).get("project", {})
            except (OSError, tomllib.TOMLDecodeError):
                continue
            if proj.get("name"):
                deps = [_norm(re.split(r"[\s<>=!~\[;(@]", d, maxsplit=1)[0]) for d in proj.get("dependencies", [])]
                members[_norm(proj["name"])] = (str(pp.parent.relative_to(src)), deps)
    by_path = {path: name for name, (path, _) in members.items()}
    missing = [r for r in roots if r not in by_path]
    if missing:
        raise ConsoleError(f"this mnem-cloud commit has no {', '.join(missing)}; it is too old or too new for this "
                           f"archivist")
    out, todo = [], [by_path[r] for r in roots]
    while todo:
        name = todo.pop(0)
        path, deps = members[name]
        if path in out:
            continue
        out.append(path)
        todo.extend(d for d in deps if d in members)
    return out


def archivist_fingerprint(archivist_root: Path = REPO_ROOT) -> str:
    """A fingerprint of the archivist packages a console build installs (every file that ships: sources, pyprojects
    and package data such as content's yType snapshots and taxonomies). A
    build carries it in its folder name, so an updated archivist never runs an old copy of, say, the signing queue."""
    h = hashlib.sha256()
    for pkg in ARCHIVIST_PACKAGES:
        root = archivist_root / "services" / pkg
        for f in sorted(root.rglob("*")):
            rel = f.relative_to(root)
            if (not f.is_file()
                    or any(part in (".venv", "tests", "__pycache__", "node_modules", "build", "dist")
                           or part.startswith(".") or part.endswith(".egg-info") for part in rel.parts)):
                continue
            h.update(f"{pkg}/{rel.as_posix()}\0".encode())
            h.update(hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()[:16]


def require_commit(checkout: Path, commit: str, *, run: Run = _run, fetch: bool = True) -> str:
    """`commit` as a full commit the checkout holds, fetching once when it does not (read only: `git fetch`)."""
    commit = (commit or "").strip().lower()
    if not _COMMIT.fullmatch(commit):
        raise ConsoleError(f"{commit!r} is not a full 40-character commit (give the whole hash)")
    if not (checkout / "services" / "web").is_dir() or not (checkout / "services" / "mnem-toolbox").is_dir():
        raise ConsoleError(f"{checkout} is not a mnem-cloud checkout (no services/web, services/mnem-toolbox)")

    def has() -> bool:
        try:
            run(["git", "-C", str(checkout), "cat-file", "-e", f"{commit}^{{commit}}"], stdout=subprocess.PIPE,
                quiet=True)
            return True
        except subprocess.CalledProcessError:
            return False
        except OSError as e:
            raise ConsoleError(f"cannot run git ({e})") from None
    if has():
        return commit
    if fetch:
        try:
            run(["git", "-C", str(checkout), "fetch", "--quiet", "origin"], stdout=subprocess.PIPE, quiet=True,
                timeout=120)
        except (subprocess.CalledProcessError, OSError):
            raise ConsoleError(f"{checkout}: `git fetch` failed; mnem-cloud {commit[:12]} is not there") from None
        if has():
            return commit
    raise ConsoleError(f"{checkout} does not have mnem-cloud {commit[:12]} (fetched: {fetch})")


def build_dir(tools_dir: Path, commit: str, fingerprint: str) -> Path:
    return tools_dir / "console" / f"{commit}-{fingerprint}"


def check_s4a(src: Path) -> None:
    for rel, marker in S4A_MARKERS:
        try:
            text = (src / rel).read_text()
        except OSError:
            text = ""
        if marker not in text:
            raise ConsoleError("this mnem-cloud commit is older than the local console (it lacks secrets from files "
                               "and the hand's token-gated signing queue, mnem-cloud #471); use a newer commit")


def adopt(tools_dir: Path, checkout: Path, *, python: str, run: Run = _run, say=print,
          archivist_root: Path = REPO_ROOT, commit: Optional[str] = None) -> dict:
    """Build the console at the checkout's commit, with this archivist's packages, into
    <tools>/console/<commit>-<archivist fingerprint>/ (idempotent: a finished build is reused). Returns its record."""
    if not hasattr(tarfile, "data_filter"):
        raise ConsoleError("adopting the console needs Python 3.11.4 or newer (a safe archive extraction)")
    # a named commit (an upgrade's pin) is exported as it is, whatever the working tree holds; HEAD must be clean
    commit = require_commit(checkout, commit, run=run) if commit else checkout_commit(checkout, run=run)
    fp = archivist_fingerprint(archivist_root)
    dest = build_dir(tools_dir, commit, fp)
    rec_path = dest / "console.json"
    (tools_dir / "console").mkdir(parents=True, exist_ok=True)
    with open(tools_dir / "console" / ".adopt.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConsoleError("another `arann adopt … console` is running on this machine; wait for it") from None
        if rec_path.is_file():
            say(f"  console {commit[:12]}: already built with this archivist")
            return json.loads(rec_path.read_text())
        if dest.exists():
            shutil.rmtree(dest)                          # an unfinished build: start it again
        dest.mkdir(parents=True)
        src = dest / "src"
        src.mkdir()
        say(f"  console {commit[:12]}: exporting the commit")
        with tempfile.TemporaryDirectory() as td:
            tar = Path(td) / "src.tar"
            run(["git", "-C", str(checkout), "archive", "--format=tar", "-o", str(tar), commit])
            with tarfile.open(tar) as t:
                t.extractall(src, filter="data")
        check_s4a(src)
        closure = cloud_closure(src)
        venv = dest / "venv"
        say(f"  console {commit[:12]}: making its Python environment")
        run(["uv", "venv", "--python", python, str(venv)])
        vpy = str(venv / "bin" / "python")
        # mnem-core first: it is on no package index (a stranger could take the name there), only in this wheelhouse
        wheels = archivist_root / "services" / "_wheels"
        run(["uv", "pip", "install", "--python", vpy, "--no-index", "--find-links", str(wheels), "--no-deps",
             "--require-hashes", "-r", str(wheels / "mnem-core.txt")])
        run(["uv", "pip", "install", "--python", vpy,
             *(str(archivist_root / "services" / p) for p in ARCHIVIST_PACKAGES)])
        run(["uv", "pip", "install", "--python", vpy, "--no-sources",
             *(str(src / p) for p in closure), *SERVERS,
             *(a for r in RUNTIME_REQUIREMENTS if (src / r).is_file() for a in ("-r", str(src / r)))])
        front = src / "services" / "web" / "frontend"
        say(f"  console {commit[:12]}: building its pages")
        run(["npm", "ci"], cwd=front)
        run(["npm", "run", "build"], cwd=front)
        if not (front / "dist" / "index.html").is_file():
            raise ConsoleError("the console's pages did not build (no frontend/dist/index.html)")
        rec = {"format": "arann-console/1", "commit": commit, "archivist": fp, "source": str(checkout),
               "python": vpy, "spa": str(front / "dist"), "built_at": int(time.time())}
        tmp = rec_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=2) + "\n")
        tmp.replace(rec_path)                            # written last: its presence means the build finished
        say(f"  console {commit[:12]}: built")
        return rec


# ---- install / uninstall, per deployment ---------------------------------------------------------------------

@dataclass(frozen=True)
class Places:
    data: Path

    @property
    def folder(self) -> Path:
        return self.data / "console"

    @property
    def current(self) -> Path:                           # the symlink the manifest's services run from
        return self.folder / "current"

    @property
    def acts(self) -> Path:                              # the session's queue of approved acts, and its switch
        return self.folder / "acts"

    @property
    def live(self) -> Path:                              # the build the running console services were started from
        return self.folder / "live"                      # (by converge); absent or stale: not known


def _set_live(pl: "Places", target: Optional[Path]) -> None:
    """Say which build the running console services were (re)started from; None: not known."""
    try:
        if target is None:
            pl.live.unlink(missing_ok=True)
            return
        tmp = pl.folder / ".live.tmp"
        tmp.write_text(str(Path(target).resolve()) + "\n")
        tmp.replace(pl.live)
    except OSError:
        with contextlib.suppress(OSError):
            pl.live.unlink(missing_ok=True)


def _live(pl: "Places") -> Optional[Path]:
    try:
        return Path(pl.live.read_text().strip())
    except OSError:
        return None


def _point(pl: "Places", target: Path) -> None:
    """Point <data>/console/current at a build, atomically. What runs is no longer known to be its build: `live`
    goes first (only a converge's restart that succeeded says it again), so a stale `live` can never make a
    converge skip a move; at worst it costs a restart."""
    pl.folder.mkdir(mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        pl.live.unlink(missing_ok=True)
    tmp = pl.folder / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(target)
    tmp.replace(pl.current)


def installed(data: Path) -> Optional[dict]:
    """The console this deployment runs, or None."""
    rec = Places(data).current / "console.json"
    try:
        return json.loads(rec.read_text())
    except (OSError, ValueError):
        return None


def stale(data: Path, archivist_root: Path = REPO_ROOT) -> Optional[str]:
    """Why the installed console no longer matches this archivist (it was updated since), or None."""
    rec = installed(data)
    if not rec:
        return None
    if rec.get("archivist") != archivist_fingerprint(archivist_root):
        return ("the custodian console here was built with an older version of this archivist; rebuild it: "
                "arann adopt <dep> console <mnem-cloud checkout>, then arann console <dep> install")
    return None


def adopted(tools_dir: Path) -> list[dict]:
    """Every finished console build on this machine, newest built first. Each record carries `dir`, its folder: the
    folder's name (commit-fingerprint) is the truth, and a record that disagrees with it is not offered."""
    out = []
    for p in sorted((tools_dir / "console").glob("*/console.json")):
        m = _BUILD.fullmatch(p.parent.name)
        if not m or p.parent.is_symlink():
            continue
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("commit") != m.group(1) or rec.get("archivist") != m.group(2):
            continue
        out.append({**rec, "dir": str(p.parent)})
    return sorted(out, key=lambda r: r.get("built_at", 0), reverse=True)


def _owners(emails: Sequence[str]) -> str:
    clean = []
    for e in emails:
        e = _email(e)
        if e not in clean:
            clean.append(e)
    if not clean:
        raise ConsoleError("name at least one owner: --owner you@example.org")
    return ",".join(clean)


def _pick_build(data: Path, tools_dir: Path, *, owners: Sequence[str], commit: Optional[str] = None,
                archivist_root: Path = REPO_ROOT) -> tuple:
    """The checks install makes before anything changes (founded, a build for this archivist, owners): (build, owners)."""
    if not (data / "founding.json").is_file():
        raise ConsoleError("found the archive first (arann begin): the console needs its founding record")
    fp = archivist_fingerprint(archivist_root)
    every = adopted(tools_dir)
    builds = [b for b in every if b["archivist"] == fp]
    if commit:
        builds = [b for b in builds if b["commit"].startswith(commit.lower())]
        if len({b["commit"] for b in builds}) > 1:
            raise ConsoleError(f"{commit} matches more than one built commit: "
                               f"{', '.join(sorted(b['commit'][:12] for b in builds))}; give more of it")
    if not builds:
        stale = " (the builds here were made with another version of this archivist: adopt again)" \
            if every and not commit else ""
        raise ConsoleError("no console is built on this machine for this archivist: arann adopt <dep> console "
                           "<mnem-cloud checkout>" + (f" (none matches {commit})" if commit else stale))
    return builds[0], _owners(owners)


def _install(data: Path, tools_dir: Path, *, owners: Sequence[str], custodian_words: Callable[[], str],
            commit: Optional[str] = None, store: Optional[secretstore.FileStore] = None, say=print,
            archivist_root: Path = REPO_ROOT) -> dict:
    """Turn the console on for this deployment: point it at an adopted build, make its secrets (kept when they
    exist, so a re-install never changes a password pepper), and record the owners. The services start with the
    next `arann up`. `custodian_words` reads the custodian's words from the operator vault (never printed)."""
    rec, owner_list = _pick_build(data, tools_dir, owners=owners, commit=commit, archivist_root=archivist_root)
    store = store or secretstore.FileStore(data)
    made = _random_secrets(store)
    words = custodian_words()
    if not store.has("console-custodian-key") or store.get("console-custodian-key") != words:
        store.put("console-custodian-key", words)
        made.append("console-custodian-key")
    store.put("console-owners", owner_list)
    pl = Places(data)
    pl.folder.mkdir(mode=0o700, exist_ok=True)
    target = Path(rec["dir"])
    _point(pl, target)
    say(f"  console {rec['commit'][:12]} installed for this archive; owners: {owner_list}")
    if made:
        say(f"  made: {', '.join(made)} (owner-only files; never shown)")
    return rec


def _random_secrets(store: secretstore.FileStore) -> list[str]:
    """Make each random secret that is not there yet."""
    made = [name for name in RANDOM_SECRETS if not store.has(name)]
    for name in made:
        store.put(name, _secrets.token_urlsafe(48))
    return made


def acts_on(data: Path) -> bool:
    """Whether the console may act: the file its session reads at every approval."""
    try:
        return json.loads((Places(data).acts / "on.json").read_text()).get("on") is True
    except (OSError, ValueError, AttributeError):
        return False


def _set_acts(pl: "Places", on: bool) -> None:
    pl.folder.mkdir(mode=0o700, exist_ok=True)
    pl.acts.mkdir(mode=0o700, exist_ok=True)
    tmp = pl.acts / ".on.tmp"
    tmp.write_text(json.dumps({"on": bool(on)}) + "\n")
    tmp.replace(pl.acts / "on.json")


def _switch_written(pl: "Places") -> tuple:
    """Which write of the switch is the last one: every write is a new file."""
    st = (pl.acts / "on.json").stat()
    return st.st_ino, st.st_mtime_ns


def acts(m, on: bool, *, backend=None, restart=None, check=None, say=print, wait: float = 30.0) -> None:
    """Let the console act (approve, seat, fund, make a book), or stop it (S2g). OFF until the person says so.

    On: the build and the manifest must both know how; then the console's services that run are restarted, so what
    accepts an act is what was just checked, and only then is the switch written. Any failure leaves it off. Off is at
    once and restarts nothing; an act already accepted is finished."""
    pl = Places(m.data)
    if not on:
        _set_acts(pl, False)                             # at once, whatever else runs
    with _console_lock(m.data, wait=wait, say=say):
        if not on:
            _set_acts(pl, False)                         # an `acts on` that was running has ended: off is the last word
            say("  the console's acts are off (an act already approved is finished)")
            return
        if installed(m.data) is None:
            raise ConsoleError(f"the custodian console is not installed here: arann console {m.deployment} install")
        src = pl.current / "src"
        for rel, marker in ACTS_MARKERS:
            if marker not in ((src / rel).read_text() if (src / rel).is_file() else ""):
                raise ConsoleError("the installed console is older than this: move it to a newer mnem-cloud commit first "
                                   f"(arann console {m.deployment} converge <commit>)")
        env = {n: m.service(n).env for n in ACTS_SERVICES}
        if not (env["console-session"].get("CHAIN_TASKS_LOCAL_DIR") and env["console-hand"].get("MNEM_KEYRING_SAVE") == "1"
                and "MNEM_OPERATOR_PQ_WORDS" in env["console-hand"]
                and env["console"].get("MNEM_SESSION_TOKEN_FILE")):
            raise ConsoleError(f"this archive's manifest is older than this: arann init {m.deployment} --refresh")
        _set_acts(pl, False)                             # stays off if anything below fails
        ours = _switch_written(pl)
        if backend is None:
            from .cli import backend_for
            backend = backend_for(m)
        from .backends import label_for
        running = [n for n in SERVICES if backend.is_running(label_for(m.deployment, n))]
        names = [n for n in ACTS_SERVICES if n in running]
        if names:
            why = _ready_to_restart(m, backend, names, check=check)
            if why:
                raise ConsoleError(why)
            try:
                (restart or _restart)(m, backend, say=say, names=names)
            except ConsoleError as e:
                raise ConsoleError(f"{e}. The acts stay off; to start the console again: arann up {m.deployment}") from None
        if _switch_written(pl) != ours:                  # an `acts off` came meanwhile: it wins
            raise ConsoleError("the acts were turned off while they were being turned on, so they stay off")
        _set_acts(pl, True)
        say("  the console's acts are ON: what an owner approves in it is signed with the custodian key"
            + ("" if names else " (it starts with the next arann up)"))
        say(f"  an act that needs sudo asks for it: keep `arann sign {m.deployment}` open in your own terminal")


def _uninstall(data: Path, *, purge: bool = False, store: Optional[secretstore.FileStore] = None, say=print) -> None:
    """Turn the console off (its services stop being started). The copy of the custodian's words always goes (install
    makes it again from the operator vault); the pepper, session secret and token stay unless `purge`, so a
    re-install keeps every login working. Its accounts stay in the archive's Datastore either way."""
    pl = Places(data)
    if acts_on(data):
        _set_acts(pl, False)                             # a console installed again later starts with its acts off
    (pl.acts / "queue.sqlite").unlink(missing_ok=True)   # and with no act approved in this one
    if pl.current.is_symlink() or pl.current.exists():
        pl.current.unlink()
    store = store or secretstore.FileStore(data)
    store.remove("console-custodian-key")                # a copy of the vault's words: never kept off (install remakes it)
    if purge:
        for name in SECRETS:
            if store.has(name):
                store.remove(name)
        say("  console removed, and its secrets (every console password stops working)")
    else:
        say("  console turned off; its custodian key copy is removed, its other secrets and accounts are kept "
            "(arann console install turns it on again)")


# ---- logins: the console's accounts, made in the person's own terminal (S4c, plan §2.5) ------------------------------

#: `arann console <dep> user <action>` → `python -m auth_service.admin <command>`
USER_ACTIONS = {"add": "create-user", "reset-password": "reset-password", "reset-2fa": "reset-2fa",
                "show": "show", "disable": "disable-user", "enable": "enable-user"}
#: these print a one-time password or an authenticator key: only at the person's own terminal, never into a chat
PRINTS_SECRETS = ("add", "reset-password", "reset-2fa")
#: set by coding agents' command runners (Claude Code, Codex, Cursor, …): their output reaches the model. Set counts,
#: even when empty. CURSOR_TRACE_ID is set in Cursor's integrated terminal for a person typing there too; it stays,
#: and the refusal tells them to use another terminal.
AGENT_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CURSOR_AGENT", "CURSOR_TRACE_ID", "AIDER_MODEL",
                 "GEMINI_CLI", "OPENCODE")
#: every CODEX_* variable is Codex's own, except CODEX_HOME, which the person sets for themselves
AGENT_PREFIXES = (("CODEX_", ("CODEX_HOME",)),)
#: these lock the owner out, so no coding agent runs them (no tty or retype asked: nothing secret is printed)
NO_AGENT = ("disable",)
#: what admin's clipboard needs on Linux (X11 or Wayland); passed on only with --to-clipboard
CLIPBOARD_ENV = ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "XAUTHORITY")


def _agent_marker(env=os.environ) -> Optional[str]:
    """The first coding agent's marker set in `env`, or None."""
    for k in AGENT_MARKERS:
        if k in env:
            return k
    for prefix, spared in AGENT_PREFIXES:
        for k in sorted(env):
            if k.startswith(prefix) and k not in spared:
                return k
    return None


def user_argv(m, action: str, email: str, *, name: Optional[str] = None, to_clipboard: bool = False,
              password_stdin: bool = False) -> list[str]:
    if action not in USER_ACTIONS:
        raise ConsoleError(f"user {action}: one of {', '.join(USER_ACTIONS)}")
    email = _email(email)
    if to_clipboard and action != "reset-password":
        raise ConsoleError("--to-clipboard is for reset-password only")
    if password_stdin and (action != "reset-password" or to_clipboard):
        raise ConsoleError("--password-stdin is for reset-password only, and not with --to-clipboard")
    if name is not None and action != "add":
        raise ConsoleError("--name is for add only")
    if name is not None and (not name.strip() or _unsafe_name(name) or len(name) > 200):
        raise ConsoleError("--name is one line of up to 200 characters, with a letter in it and no hidden or control "
                           "characters")
    py = Places(m.data).current / "venv" / "bin" / "python"
    argv = [str(py), "-m", "auth_service.admin", USER_ACTIONS[action], email]
    if name is not None:
        argv.append(f"--name={name.strip()}")            # one token: a name starting with '-' stays a name
    if to_clipboard:
        argv.append("--to-clipboard")
    if password_stdin:
        argv.append("--password-stdin")
    return argv


def _at_the_person_s_terminal(email: str, env=os.environ) -> Optional[str]:
    """Why this is not the person's own terminal, or None. A guard for honest agents, not a hard boundary: a program
    that drives a terminal can still type. Stdin and stdout must be a terminal, no coding agent's marker may be
    set, and the person types the email again on /dev/tty."""
    import getpass
    import sys
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return "it is not at a terminal"
    marked = _agent_marker(env)
    if marked:
        return f"a coding agent runs it ({marked} is set)"
    try:
        again = getpass.getpass("it prints a one-time secret here; type the email again to go on: ")
    except (EOFError, OSError):                          # (Ctrl-C goes on up: the CLI says "stopped", exit 130)
        return "it could not ask at the terminal"
    if again.strip().lower() != email.strip().lower():
        return "the email typed again did not match"
    return None


def user(m, action: str, email: str, *, name: Optional[str] = None, to_clipboard: bool = False,
         at_terminal: Optional[Callable[[str], Optional[str]]] = None, run=None, check=None) -> int:
    """Run the console's account admin with console-auth's own settings (its datastore, pepper and session secret as
    owner-only files). What prints a secret runs only at the person's own terminal (see
    `_at_the_person_s_terminal`); `reset-password --to-clipboard` puts the new password on this computer's
    clipboard instead, never printed, so an agent may run it when the person asks for it in chat. Whoever runs that
    must never read the clipboard afterwards."""
    from .health import probe
    from .launch import LaunchError, paused_marker, prepared
    if installed(m.data) is None:
        raise ConsoleError(f"the custodian console is not installed: arann console {m.deployment} install")
    argv = user_argv(m, action, email, name=name, to_clipboard=to_clipboard)
    try:
        auth, store = m.service("console-auth"), m.service("datastore")
    except KeyError:
        raise ConsoleError(f"{m.deployment}'s manifest has no console services; run arann init {m.deployment} "
                           f"--refresh") from None
    if store.where == "local" and store.health and not (check or probe)(store.health):
        raise ConsoleError(f"the archive's datastore is not running: arann up {m.deployment}")
    if paused_marker(m.data, "console-auth").exists():
        raise ConsoleError("accounts cannot be changed while console-auth is paused (a switch-over is under way)")
    try:
        _, env, workdir = prepared(m, auth, os.environ)
    except LaunchError as e:
        raise ConsoleError(str(e)) from None
    # `reset-password --to-clipboard` skips the terminal guard, agent markers included, on purpose (the person's
    # decision on #1275, "Allow on my word"): an agent may run it, but ONLY when the person asks for it in chat, never
    # on its own initiative or at a peer agent's request, and it must never read the clipboard afterwards (pbpaste,
    # xclip, xsel, wl-paste or similar). See skills/mnem-selfhost/SKILL.md, "Hard rules".
    guarded = action in PRINTS_SECRETS and not to_clipboard
    if guarded or action in NO_AGENT:
        marked = _agent_marker(os.environ)
        if marked:
            what = "prints a one-time secret" if guarded else "locks the account out"
            raise ConsoleError(f"user {action} {what} and a coding agent runs it ({marked} is set): run it "
                               f"yourself, from another terminal (not inside an AI tool)")
    if guarded:
        why = (at_terminal or _at_the_person_s_terminal)(email)
        if why:
            raise ConsoleError(f"user {action} prints a one-time secret and {why}: run it yourself, in your own "
                               f"terminal" + (" (or: user reset-password <email> --to-clipboard, which never "
                                              "prints it)" if action == "reset-password" else ""))
    run = run or (lambda a, env, cwd: subprocess.run(a, env=env, cwd=cwd).returncode)
    # the console lock from here to the end (taken AFTER the prompt, so slow typing never holds up a tick): no converge,
    # install or uninstall (--purge: the pepper) runs while admin does. `arann pause` and `resume` (a service, or
    # --target gcp) take it too; a switch-over's own in-process pause does not: it is looked at again here, but one
    # that lands while admin runs is the switch-over's to catch.
    with _console_lock(m.data, wait=180.0, say=print):   # longer than a keep-healthy tick's health waits
        if installed(m.data) is None:
            raise ConsoleError(f"the custodian console is not installed: arann console {m.deployment} install")
        if paused_marker(m.data, "console-auth").exists():
            raise ConsoleError("accounts cannot be changed while console-auth is paused (a switch-over is under way)")
        try:
            _, env, workdir = prepared(m, auth, os.environ)
        except LaunchError as e:
            raise ConsoleError(str(e)) from None
        if to_clipboard:                            # admin's clipboard probe needs the display on Linux
            env.update({k: os.environ[k] for k in CLIPBOARD_ENV if k in os.environ})
        rc = run(argv, env=env, cwd=workdir)
    return 1 if rc < 0 else rc                      # a negative code: killed by a signal


def owners(data: Path, *, store: Optional[secretstore.FileStore] = None) -> list[str]:
    """The emails `arann console install --owner` recorded (emails only: the file is one of the secrets folder's, but
    holds no secret). Empty when there are none or the file cannot be read."""
    try:
        raw = (store or secretstore.FileStore(data)).get("console-owners")
    except secretstore.SecretError:
        return []
    return [e for e in (x.strip() for x in raw.split(",")) if _EMAIL.match(e)]


#: what a one-time password is made of: 20 characters from an alphabet with no look-alikes (as auth_service.admin makes
#: its own), so a person can read it off a page and type it
_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def new_password() -> str:
    return "".join(_secrets.choice(_PASSWORD_ALPHABET) for _ in range(20))


def set_password(m, email: str, password: str, *, run=None, check=None) -> None:
    """Give an owner's console login a password the CALLER made (the Archivist UI's "Show my console password": it
    shows the new one once, behind the wallet sign-in). The password goes to `auth_service.admin reset-password
    --password-stdin` on its standard input, never an argument or a file, and nothing it prints is passed on.
    No terminal is needed because nothing secret is printed here, but a coding agent's marker refuses it (as `user`
    does for what prints a secret): the caller picks the password, so an agent must not be able to. The authenticator stays."""
    from .health import probe
    from .launch import LaunchError, paused_marker, prepared
    marked = _agent_marker(os.environ)
    if marked:      # the caller chose this secret: a coding agent may not set a login's password (the wallet-gated UI
        # path strips these markers from the helper's environment; a process that merely sets them is not a guard)
        raise ConsoleError(f"a coding agent runs this ({marked} is set): a password is set from the Archivist UI, "
                           "behind the wallet sign-in, or by you with `arann console <dep> user reset-password`")
    if installed(m.data) is None:
        raise ConsoleError(f"the custodian console is not installed: arann console {m.deployment} install")
    argv = user_argv(m, "reset-password", email, password_stdin=True)
    if not 8 <= len(password) <= 200 or "\n" in password or "\r" in password:
        raise ConsoleError("a password is one line of 8 to 200 characters")
    try:
        auth, store = m.service("console-auth"), m.service("datastore")
    except KeyError:
        raise ConsoleError(f"{m.deployment}'s manifest has no console services; run arann init {m.deployment} "
                           f"--refresh") from None
    if store.where == "local" and store.health and not (check or probe)(store.health):
        raise ConsoleError(f"the archive's datastore is not running: arann up {m.deployment}")
    run = run or (lambda a, env, cwd, stdin: subprocess.run(a, env=env, cwd=cwd, input=stdin, text=True,
                                                            capture_output=True, timeout=120))
    with _console_lock(m.data, wait=180.0):
        if installed(m.data) is None:
            raise ConsoleError(f"the custodian console is not installed: arann console {m.deployment} install")
        if paused_marker(m.data, "console-auth").exists():
            raise ConsoleError("accounts cannot be changed while console-auth is paused (a switch-over is under way)")
        try:
            _, env, workdir = prepared(m, auth, os.environ)
        except LaunchError as e:
            raise ConsoleError(str(e)) from None
        try:
            r = run(argv, env=env, cwd=workdir, stdin=password + "\n")
        except (subprocess.TimeoutExpired, OSError) as e:
            raise ConsoleError(f"the login service did not finish ({type(e).__name__}); the password may or may not "
                               "have changed: make another") from None
    if r.returncode != 0:
        why = [x for x in (r.stderr or "").strip().splitlines() if x.strip()]
        line = (why[-1] if why else f"exit {r.returncode}").replace(password, "…").replace(repr(password), "…")
        raise ConsoleError("the login service refused: " + line[:200])


# ---- converge: an upgrade moves the console to a pinned commit (S6, `arann upgrade`) ---------------------------------

def _show(checkout: Path, commit: str, rel: str, run: Run) -> str:
    try:
        out = run(["git", "-C", str(checkout), "show", f"{commit}:{rel}"], stdout=subprocess.PIPE, quiet=True).stdout
    except (subprocess.CalledProcessError, OSError):
        return ""
    return out.decode(errors="replace") if isinstance(out, bytes) else str(out or "")


def can_converge(m, commit: str, checkout: Optional[Path], *, run: Run = _run) -> Optional[str]:
    """Why the console cannot move to `commit`, or None. Cheap and safe for a preflight: nothing moves (a `git
    fetch` in the checkout only when it lacks the commit)."""
    if installed(m.data) is None:
        return "the custodian console is not installed here (nothing to move)"
    if checkout is None:
        return f"no mnem-cloud checkout is known for the console: arann console {m.deployment} source <path>"
    try:
        require_commit(Path(checkout), commit, run=run)
    except ConsoleError as e:
        return str(e)
    for rel, marker in S4A_MARKERS:
        if marker not in _show(Path(checkout), commit, rel, run):
            return (f"mnem-cloud {commit[:12]} is older than the local console (no secrets from files or token-gated "
                    f"signing queue, mnem-cloud #471)")
    return None


def source_checkout(m) -> Optional[Path]:
    """The mnem-cloud checkout upgrades build from: `arann console <dep> source <path>`, else the one the installed
    build was adopted from."""
    try:
        p = (Places(m.data).folder / "source").read_text().strip()
        if p:
            return Path(p)
    except OSError:
        pass
    src = (installed(m.data) or {}).get("source")
    return Path(src) if src else None


def set_source(m, checkout: Path) -> None:
    checkout = Path(checkout).expanduser().resolve()
    if not (checkout / "services" / "web").is_dir() or not (checkout / "services" / "mnem-toolbox").is_dir():
        raise ConsoleError(f"{checkout} is not a mnem-cloud checkout (no services/web, services/mnem-toolbox)")
    if not (checkout / ".git").exists():
        raise ConsoleError(f"{checkout} is not a git checkout (converge exports commits from its history)")
    pl = Places(m.data)
    pl.folder.mkdir(mode=0o700, exist_ok=True)
    tmp = pl.folder / ".source.tmp"
    tmp.write_text(str(checkout) + "\n")
    tmp.replace(pl.folder / "source")


def _restart(m, backend, *, say, names: Sequence[str] = SERVICES, check=None, timeout: float = 60.0) -> None:
    """Stop the named console services and start them again from <data>/console/current, in order, each waiting
    for its health check (a process that dies ends the wait at once). The rest of the archive is not touched."""
    from . import controller
    from .backends import label_for
    from .health import wait_healthy
    check = check or controller.probe
    svcs = [m.service(n) for n in SERVICES if n in names]
    for svc in reversed(svcs):
        backend.stop(label_for(m.deployment, svc.name))
    for svc in svcs:
        label = label_for(m.deployment, svc.name)
        say(f"  {svc.name}: starting")
        backend.start(label, controller.launcher_argv(m, svc), controller.unit_env(), controller.log_path(m, svc))
        began = time.monotonic()
        alive = lambda: backend.is_running(label) or time.monotonic() - began < controller.START_GRACE  # noqa: E731
        if not wait_healthy(svc.health, timeout=timeout, check=check, alive=alive):
            backend.stop(label)                          # never left crash-looping under KeepAlive
            raise ConsoleError(f"{svc.name} did not become healthy within {timeout:.0f}s; see "
                               f"{controller.log_path(m, svc)}")
        say(f"  {svc.name}: up")


def told_of_directory(m, *, backend=None, check=None, say=print, wait: float = 30.0) -> None:
    """The people directory was just made: start the console's session again if it runs, since it reads which book that is
    when it starts (`launch.prepared`). Nothing to do where the console is not installed or not running."""
    if installed(m.data) is None:
        return
    from .backends import label_for
    if backend is None:
        from .cli import backend_for
        backend = backend_for(m)
    with _console_lock(m.data, wait=wait, say=say):
        if backend.is_running(label_for(m.deployment, "console-session")):
            why = _ready_to_restart(m, backend, ["console-session"], check=check)
            if why:
                raise ConsoleError(why)
            _restart(m, backend, say=say, names=["console-session"], check=check)


def _ready_to_restart(m, backend, names: Sequence[str], *, check=None) -> Optional[str]:
    """Why the named console services cannot be restarted now (what they need is down), or None."""
    from . import controller
    from .backends import label_for
    check = check or controller.probe
    for n in names:
        svc = m.service(n)
        for rq in svc.requires:
            if not Path(rq.path).exists():
                return f"{n}: {rq.hint}"
        needs, todo = [], list(svc.depends_on)          # through the other console services to the archive's own
        while todo:
            d = todo.pop(0)
            if d in needs:
                continue
            needs.append(d)
            if d in SERVICES or m.service(d).where == "local":   # a moved-up one's own needs are its host's
                todo.extend(m.service(d).depends_on)
        for d in needs:
            dep = m.service(d)
            if d in SERVICES:
                if d in names:                           # restarted with it
                    continue
                if not backend.is_running(label_for(m.deployment, d)) or (
                        dep.health and not dep.health.process and not check(dep.health)):
                    return (f"{n} needs {d}, which is not running and healthy: arann up {m.deployment} first "
                            f"(or move the console while it is stopped)")
                continue
            if dep.where != "local":                     # moved up: no local unit; its health speaks for it
                if not dep.health or dep.health.process:
                    return f"{n} needs {d} (on {dep.where}), which has no health check to ask"
                if not check(dep.health):
                    return f"{n} needs {d} (on {dep.where}), which does not answer its health check"
                continue
            if not backend.is_running(label_for(m.deployment, d)) or (dep.health and not dep.health.process
                                                                      and not check(dep.health)):
                return f"{n} needs {d}, which is not running and healthy: arann up {m.deployment} first"
        if svc.health and not svc.health.process and not check(svc.health):
            return (f"{n} is running but does not answer its health check (crash-looping?); fix it first "
                    f"(see its log), so a failed move is never blamed on the new commit")
    return None


def entries(rec: dict, version: str) -> dict:
    """installed.json entries for the four local console services."""
    return {n: {"where": "local", "source": "console", "version": version, "commit": rec["commit"],
                "detail": {"tool_dir": rec["dir"], "archivist": rec["archivist"]}} for n in SERVICES}


@contextlib.contextmanager
def _console_lock(data: Path, *, wait: "bool | float" = False, say=None):
    """One console change at a time per deployment: converge, install, uninstall, and (so neither undoes a move
    half-way) `arann down`, `delete` and keep-healthy's tick. `wait`: True blocks until the one running ends; a
    number waits at most that many seconds (a keep-healthy tick is short); False refuses at once."""
    pl = Places(data)
    pl.folder.mkdir(mode=0o700, exist_ok=True)
    with open(pl.folder / ".converge.lock", "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            busy = ("another console change (converge, install, uninstall, a user action), an arann down or a "
                    "keep-healthy tick is running for this archive; wait for it")
            if wait is False:
                raise ConsoleError(busy) from None
            if say:
                say("  a console change (or an arann upgrade, which holds it for its whole converge) is running for this "
                    "archive; waiting for it to finish (Ctrl-C stops waiting)")
            if wait is True:
                fcntl.flock(fh, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + float(wait)
                while True:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise ConsoleError(f"{busy} (waited {float(wait):.0f}s)") from None
                        time.sleep(0.25)
        yield


def console_lock(data: Path, *, wait: "bool | float" = False, say=None):
    """`_console_lock` for `arann down`, `delete` and keep-healthy: a nullcontext where no console was ever set up
    (no <data>/console). Never nest it: flock is per open file, so a second take in the same process (say,
    `arann upgrade` calling down inside a converge) waits forever."""
    return _console_lock(data, wait=wait, say=say) if Places(Path(data)).folder.is_dir() else contextlib.nullcontext()


def converge(m, commit: str, *, checkout: Optional[Path] = None, say=print, backend=None, run: Run = _run,
             python: Optional[str] = None, restart=_restart, record=None, release=None, by: str = "arann console",
             check=None, archivist_root: Path = REPO_ROOT, wait: float = 300.0, lock_held: bool = False) -> dict:
    """Move this archive's custodian console to mnem-cloud `commit` (S6's upgrade, or putting one back).

    Before the switch: check it can (`can_converge`), that what the running console services need is up, and build
    (or reuse) the commit. Any ConsoleError from here means NOTHING MOVED (every failure is a ConsoleError).
    The switch: point <data>/console/current at the build and restart exactly the console services that were
    running (none: it starts with the next `arann up`). A failure there puts the previous build back, restarts
    those same services, and raises ConsoleError. Then installed.json is recorded; the console has moved by then,
    so a failure to record is said, not undone. The previous build stays on disk.
    The no-op (already at the commit, and what runs was started from it) does not ask health: success here says
    where the console IS, not that it is healthy (`arann status` says that)."""
    import sys
    from .backends import label_for
    commit = (commit or "").strip().lower()
    with contextlib.ExitStack() as held:
        try:                                             # waits for a keep-healthy tick (an upgrade must not fail on
            if not lock_held:                            # a timer); refused or gone: nothing moved. `lock_held`: the
                held.enter_context(_console_lock(m.data, wait=wait, say=say))   # caller (upgrade) holds it already
        except KeyboardInterrupt:                        # Ctrl-C while waiting: a refusal the caller can put back on
            raise ConsoleError("stopped waiting for another console change (nothing moved)") from None
        except ConsoleError as e:
            raise ConsoleError(f"{e} (nothing moved)") from None
        except OSError as e:
            raise ConsoleError(f"the console's folder cannot be locked ({e}) (nothing moved)") from None
        try:
            pl = Places(m.data)
            if not pl.current.is_symlink():
                raise ConsoleError(f"{pl.current} is not the link arann makes; arann console {m.deployment} install")
            before = installed(m.data) or {}
            prev_target = pl.current.resolve()
            if backend is None:
                from .cli import backend_for
                backend = backend_for(m)
            running = [n for n in SERVICES if backend.is_running(label_for(m.deployment, n))]
            rec = None
            if _COMMIT.fullmatch(commit) and \
                    build_dir(m.tools_dir, commit, archivist_fingerprint(archivist_root)).resolve() == prev_target:
                rec = next((b for b in adopted(m.tools_dir) if Path(b["dir"]).resolve() == prev_target), None)
                # already there, and what runs was started from it (or nothing runs, so the next up starts it):
                # nothing to fetch, build or restart. `current` alone is not enough: an install re-points it
                # without a restart, so running units can still be the old build.
                if rec is not None and (not running or _live(pl) == prev_target):
                    _record(m, rec, record, release, by, say)
                    say(f"  custodian console already at mnem-cloud {commit[:12]} with this archivist" +
                        ("" if running else " (it starts with the next arann up)"))
                    return rec
                # else `current` is the build already, but what runs may not be: no build, only the restart below
            if rec is None:
                checkout = Path(checkout) if checkout else source_checkout(m)
                why = can_converge(m, commit, checkout, run=run)
                if why:
                    raise ConsoleError(why)
                if running:                              # fail fast, before a build of minutes
                    why = _ready_to_restart(m, backend, running, check=check)
                    if why:
                        raise ConsoleError(why)
                built = adopt(m.tools_dir, checkout, python=python or sys.executable, run=run, say=say,
                              archivist_root=archivist_root, commit=commit)
                rec = next((b for b in adopted(m.tools_dir)
                            if b["commit"] == commit and b["archivist"] == built["archivist"]), None)
                if rec is None:
                    raise ConsoleError(f"mnem-cloud {commit[:12]} built, but its record is not readable; remove "
                                       f"{build_dir(m.tools_dir, commit, built['archivist'])} and converge again")
            # the build can take minutes, and a person's `arann up` does not wait for this lock: look again now
            running = [n for n in SERVICES if backend.is_running(label_for(m.deployment, n))]
            if running:
                why = _ready_to_restart(m, backend, running, check=check)
                if why:
                    raise ConsoleError(why)
        except ConsoleError as e:
            raise ConsoleError(f"{e} (nothing moved)") from None
        except Exception as e:  # noqa: BLE001 — a failed build, git, a backend, a bad manifest: nothing moved yet
            raise ConsoleError(f"mnem-cloud {commit[:12]} could not be prepared ({type(e).__name__}: {e}) "
                               f"(nothing moved)") from None
        restarted = switched = False                     # did the link move / the restart touch a unit yet?
        try:
            _point(pl, Path(rec["dir"]))                 # inside the try: a Ctrl-C just after the switch puts back
            switched = True
            # restart exactly what runs NOW (an `arann up` since the look started a unit from the old build; a
            # down stopped one): inside the try, so a failure even here puts the previous build back
            running = [n for n in SERVICES if backend.is_running(label_for(m.deployment, n))]
            if running:
                restarted = True
                restart(m, backend, say=say, names=running)
                _set_live(pl, Path(rec["dir"]))
        except BaseException as e:  # noqa: BLE001 — put the previous build back whatever went wrong (Ctrl-C too)
            if not switched and isinstance(e, OSError):  # the link could not be made: it never moved
                raise ConsoleError(f"could not switch the console to mnem-cloud {commit[:12]} ({e}) "
                                   f"(nothing moved)") from None
            try:
                _point(pl, prev_target)
                if restarted:                            # nothing was stopped otherwise: the old units still run
                    _set_live(pl, None)
                    restart(m, backend, say=say, names=running)
                    _set_live(pl, prev_target)
            except BaseException as again:  # noqa: BLE001
                msg = (f"mnem-cloud {commit[:12]} did not start ({e}); putting the previous console "
                       f"{before.get('commit', '?')[:12]} back failed too ({type(again).__name__}: {again}): see "
                       f"`arann console {m.deployment} status`, then arann up {m.deployment}")
                _set_live(pl, None)
                if not isinstance(again, Exception):     # Ctrl-C during the put-back: say where things are, then stop
                    say(f"  {msg}")
                    raise
                raise ConsoleError(msg) from None
            if not isinstance(e, Exception):
                raise
            raise ConsoleError(f"mnem-cloud {commit[:12]} did not start ({e}); the previous console "
                               f"{before.get('commit', '?')[:12]} was put back") from None
        _record(m, rec, record, release, by, say)
        say(f"  custodian console now at mnem-cloud {commit[:12]}" +
            (f" ({', '.join(running)} restarted)" if running else " (it starts with the next arann up)"))
        return rec


def _record(m, rec: dict, record, release, by: str, say) -> None:
    """installed.json for the four services; a failure is said, never undone (the console is where it is)."""
    try:
        if record is None:
            from . import installed as _installed
            record, release = _installed.record, release or _installed.archivist_release()
        record(m.data, m.deployment, entries(rec, (release or {}).get("version", "unknown")), by=by)
    except Exception as e:  # noqa: BLE001
        say(f"  note: installed.json could not be written ({e})")


def install(data: Path, tools_dir: Path, *, deployment: Optional[str] = None, record=None,
            is_running: Optional[Callable[[str], bool]] = None, **kw) -> dict:
    """`_install`, under the console lock; with `deployment`, also records installed.json under the same lock (so a
    converge can never land between the two). A record that cannot be written is said, not undone.
    Install re-points `current` and restarts nothing: when console units run (`is_running(name)`; not known: assume
    they do), what runs is still the build before, so the record names NO commit, and the next upgrade converges
    (a restart) instead of taking the new commit as already running."""
    say = kw.get("say", print)
    cw = kw.get("custodian_words")
    if cw is not None:                                   # the vault may prompt: never while holding the lock, and
        _pick_build(data, tools_dir, owners=kw.get("owners") or [], commit=kw.get("commit"),   # never for an
                    archivist_root=kw.get("archivist_root", REPO_ROOT))   # install that would refuse anyway
        words = cw()
        kw["custodian_words"] = lambda: words
    with _console_lock(data):
        rec = _install(data, tools_dir, **kw)
        if deployment:
            try:
                from . import installed as _installed
                record = record or _installed.record
                ent = entries(rec, _installed.archivist_release().get("version", "unknown"))
                try:
                    runs = True if is_running is None else any(is_running(n) for n in SERVICES)
                except Exception:  # noqa: BLE001 — cannot tell what runs: assume the old build does
                    runs = True
                if runs:
                    for e in ent.values():
                        e.pop("commit")
                        e["version"] = "unknown"
                        e["detail"]["pending"] = (f"mnem-cloud {rec['commit'][:12]} installed; it runs after a "
                                                  f"restart (arann console {deployment} converge {rec['commit']})")
                record(data, deployment, ent, by="arann console")
            except Exception as e:  # noqa: BLE001 — the console is installed; only the record is missing
                say(f"  note: could not record it in installed.json ({e}); upgrades will not move the console "
                    f"until `arann console {deployment} converge <commit>` records it")
                try:                                     # a missing entry is safer than one naming the old commit
                    from . import installed as _installed
                    _installed.forget(data, SERVICES, source="console")
                except Exception:  # noqa: BLE001
                    pass
        return rec




def uninstall(data: Path, *, forget=None, **kw) -> None:
    with _console_lock(data):
        _uninstall(data, **kw)
        Places(data).live.unlink(missing_ok=True)
        try:                                             # an upgrade must not go on moving a console that is gone
            if forget is None:
                from . import installed as _installed
                forget = _installed.forget
            forget(data, SERVICES, source="console")
        except Exception as e:  # noqa: BLE001 — the console is off; only the record is stale
            kw.get("say", print)(f"  note: installed.json still lists the console ({e})")


uninstall.__doc__ = _uninstall.__doc__
