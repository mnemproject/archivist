"""`arann cloud-console create-owner|reset-password|reset-2fa|show`: the logins of a self-host console, as a guided step
(docs/cloud-console-owner-design.md).

mnem cloud's `python -m auth_service.admin` makes the accounts, but it needs a Python 3.12 environment, the Google clients
and five environment variables. This module does that part: it finds (or fetches, through `uv`) a suitable Python, installs
the console's own auth package at the commit the console was deployed from, builds the environment from the deployment's
recorded settings, and runs the admin program. The person is asked for their yes, their own Google login (if it is not on
this computer) and a password. Nothing else.

What it never does: read a key, read the Google login file (it only checks that it exists), print a secret, or put the
password in an argument, the environment, a file or a log: the password goes to the admin program on its standard input.
Every effect (finding Python, installing, the Google login, the child program, the terminal) is an argument, so the tests
run no cloud and no network.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

ACTIONS = {"create-owner": "create-user", "reset-password": "reset-password", "reset-2fa": "reset-2fa", "show": "show"}
#: the admin program's own secret names: the pepper and the session secret are NAMES here, their values are read by the
#: admin program from Secret Manager with the person's own Google login (mirrors mnem-cloud ops/selfhost/deploy.py)
PEPPER_NAME = "auth-active-pepper"
SESSION_NAME = "auth-session-secret"
ADC_FILE = Path(".config") / "gcloud" / "application_default_credentials.json"
MIN_PY = (3, 12)
UV_HINT = "install uv (a small tool that fetches a suitable Python by itself): brew install uv   (or see https://docs.astral.sh/uv/)"
#: the two lines google-auth prints when the Google login has no "quota project" (harmless; see the sheet). Matched
#: exactly: any other line, even one that mentions a quota project ("Quota project X does not exist"), is shown.
_QUOTA_NOTICE = "authenticated using end user credentials from Google Cloud SDK without a quota project"
_QUOTA_WARN_LINE = "warnings.warn(_CLOUD_SDK_CREDENTIALS_WARNING)"


class OwnerError(RuntimeError):
    """A refusal said in one plain line: never a traceback, never a secret."""


@dataclass
class Target:
    deployment: str
    project: str
    archive_name: str
    repo_dir: Optional[Path]
    commit: str
    data: Path


# ---- the settings the deploy recorded -------------------------------------------------------------------------------------

def _flag(flags: list, name: str) -> Optional[str]:
    for i, f in enumerate(flags):
        if f == name and i + 1 < len(flags):
            return flags[i + 1]
        if f.startswith(name + "="):
            return f.split("=", 1)[1]
    return None


def target_from(data: Path, deployment: str, *, project: Optional[str] = None, source: Optional[str] = None) -> Target:
    """Project, archive name and the mnem-cloud checkout, from `installed.json` (the console's entries) and the settings
    file `deploy.py apply` saved (flags only). `--project` / `--source` (a mnem-cloud checkout) stand in when the deploy
    left no record."""
    from . import installed as ins
    rec = (ins.read(data).get("services") or {}) if (data / ins.FILE).is_file() else {}
    entry = next((e for e in (rec.get("auth"), rec.get("console")) if e), None) or {}
    detail = entry.get("detail") or {}
    flags: list = []
    sp = detail.get("settings")
    if sp:
        try:
            flags = json.loads(Path(sp).expanduser().read_text()).get("flags") or []
        except (OSError, ValueError):
            flags = []
    proj = project or _flag(flags, "--project") or detail.get("project")
    if not proj or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", proj):
        raise OwnerError(f"{deployment}: no console project is recorded; say which Google Cloud project it runs in: "
                         f"--project <project id>")
    name = _flag(flags, "--archive-name") or _flag(flags, "--tenant-id") or deployment
    repo = Path(source or detail.get("repo_dir") or "").expanduser() if (source or detail.get("repo_dir")) else None
    return Target(deployment, proj, name, repo, entry.get("commit") or "", data)


# ---- what the person is told ----------------------------------------------------------------------------------------------

def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def heading(t: Target, action: str, email: str) -> list[str]:
    what = {"create-owner": f"Creating the first owner login for {email}",
            "reset-password": f"Setting a new password for {email}",
            "reset-2fa": f"Setting up a new authenticator for {email}",
            "show": f"Looking at what is on file for {email}"}[action]
    return [f"{_cap(t.archive_name)} · custodian console admin", f"{what}  (Google Cloud project {t.project})", ""]


def sheet(t: Target, action: str, email: str) -> list[str]:
    """Plain, brief: what it does, the access it uses, what the login can do, isolation, risks."""
    google_risk = ["  The Google login file stays on this computer and gives any program you run the same cloud access you have,",
                   "  until you revoke it. At the end this offers to revoke it (you can sign in again any time)."]
    isolation = ["Isolation", "  Every archive has its own Google project, accounts, secrets and database. This login opens nothing else."]
    if action == "show":
        return ["What this does", f"  Shows what is on file for {email}: the account's state. It is read-only: no password or key is read or shown.",
                "What access it uses",
                f"  Your own Google login on this computer (application-default credentials), to read one account record in project {t.project}.",
                *isolation, "Risks", *google_risk]
    does = {
        "create-owner": f"Makes ONE login ({email}) for this archive's custodian console. Nobody else can sign up.",
        "reset-password": f"Sets a new password for {email}. Sign-ins already open last until they expire (12 hours). It also "
                          "revokes every AI connection that login had approved: they must be approved again.",
        "reset-2fa": f"Replaces the authenticator for {email}: a new key and new recovery codes; the old ones stop working. "
                     "Whatever was approved under the old authenticator (AI connections) is revoked too."}[action]
    write = {"reset-password": "changes one account record and reads the password pepper",
             "reset-2fa": "changes one account record"}.get(action, "writes ONE account record and reads the password pepper")
    out = ["What this does", f"  {does}",
           "What access it uses",
           f"  Your own Google login on this computer (application-default credentials). With it this program {write}",
           f"  in project {t.project}. It does nothing else there.",
           "What that login can do",
           "  Sign in to the console, and act through custodian-session, which can sign on the chain for this archive.",
           *isolation, "Risks",
           "  Your password and your authenticator app are the keys. The recovery codes are shown once: keep them on paper.",
           *google_risk]
    return out


# ---- the effects ----------------------------------------------------------------------------------------------------------

@dataclass
class Effects:
    say: Callable[[str], None] = print
    ask: Callable[[str], str] = input
    getpass: Callable[[str], str] = lambda p: __import__("getpass").getpass(p)
    is_tty: Callable[[], bool] = lambda: sys.stdin.isatty() and sys.stdout.isatty()
    which: Callable[[str], Optional[str]] = shutil.which
    #: run(argv, env=None, stdin_text=None, capture=False) -> (exit code, stderr text)
    run: Callable = None
    adc_present: Callable[[], bool] = None
    read_stdin_line: Callable[[], str] = lambda: sys.stdin.readline().rstrip("\n")
    home: Callable[[], Path] = Path.home
    environ: dict = field(default_factory=lambda: dict(os.environ))
    worktree: Callable = None
    #: why this is not the person's own terminal (None when it is): the same guard `arann console <dep> user` uses
    terminal_guard: Callable[[str], Optional[str]] = None

    def __post_init__(self):
        self.run = self.run or _run
        self.adc_present = self.adc_present or (lambda: named_credentials(self.environ) is not None
                                                or gcloud_adc_file(self.environ, self.home()).is_file())
        if self.terminal_guard is None:
            from . import console
            self.terminal_guard = lambda email: console._at_the_person_s_terminal(email, self.environ)
        if self.worktree is None:
            from .console_bridge import worktree_at
            self.worktree = worktree_at


def gcloud_adc_file(environ: dict, home: Path) -> Path:
    """Where `gcloud auth application-default login` writes the login: under CLOUDSDK_CONFIG when that is set (gcloud's
    own rule), else ~/.config/gcloud."""
    cfg = environ.get("CLOUDSDK_CONFIG")
    return (Path(cfg).expanduser() / ADC_FILE.name) if cfg else (home / ADC_FILE)


def named_credentials(environ: dict) -> Optional[Path]:
    """The file GOOGLE_APPLICATION_CREDENTIALS names, when it is set AND the file is there; else None. A name pointing at
    nothing is not a login: the run then uses (and may make) gcloud's own, and offers to revoke what it made."""
    v = environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    return Path(v).expanduser() if v and Path(v).expanduser().is_file() else None


def _run(argv, env=None, stdin_text=None, capture=False):  # pragma: no cover - the real thing
    """The child's stdout goes straight to the person's terminal (it prints their one-time key there). Its stderr is read
    here so the harmless quota-project warning can be dropped and everything else passed on unchanged."""
    p = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE if stdin_text is not None else None,
                         stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE, text=True)
    out, err = p.communicate(stdin_text)
    return p.returncode, err or ""


def filter_warnings(stderr: str) -> str:
    """Everything the child said on stderr except google-auth's quota-project notice (two lines)."""
    return "".join(l + "\n" for l in stderr.splitlines()
                   if not (_QUOTA_NOTICE in l and "UserWarning" in l) and l.strip() != _QUOTA_WARN_LINE)


# ---- steps ----------------------------------------------------------------------------------------------------------------

def _py_ok(fx: Effects, py: str) -> bool:
    code, _ = fx.run([py, "-c", f"import sys; raise SystemExit(0 if sys.version_info >= {MIN_PY} else 1)"], None, None, True)
    return code == 0


def find_python(fx: Effects) -> tuple[str, str]:
    """('python', path) for a 3.12+ already on this computer, else ('uv', path): uv fetches its own Python (it changes
    nothing else). The system `python3` is used only when it is new enough. Else a one-line stop."""
    for name in ("python3.14", "python3.13", "python3.12", "python3"):
        p = fx.which(name)
        if p and _py_ok(fx, p):
            return "python", p
    uv = fx.which("uv")
    if uv:
        return "uv", uv
    raise OwnerError(f"this computer has no Python {MIN_PY[0]}.{MIN_PY[1]} or newer, and no uv to fetch one. First "
                     f"{UV_HINT}, then run this again (nothing was changed).")


def ensure_environment(t: Target, fx: Effects, *, cache: Path) -> Path:
    """The venv for this console's auth package at its deployed commit; made once, reused. Returns its python."""
    if not t.repo_dir or not (t.repo_dir.is_dir()):
        raise OwnerError("mnem cloud's code is not on this computer: pass --source <your mnem-cloud checkout>")
    if not re.fullmatch(r"[0-9a-f]{40}", t.commit or ""):
        raise OwnerError("the console's deployed commit is not recorded: pass --commit <mnem-cloud commit> (or deploy once "
                         "more with `deploy.py apply --installed <data>/installed.json`)")
    venv = cache / "cloud-admin" / t.commit[:12]
    py = venv / "bin" / "python"
    if (venv / ".ready").is_file() and py.is_file():
        fx.say("  Python environment: ready (made before).")
        return py
    kind, tool = find_python(fx)
    fx.say("  Python: " + ("a suitable one is on this computer." if kind == "python" else
                           "none new enough here; uv fetches its own Python 3.12 for this (nothing else on this computer changes)."))
    from .console_bridge import ConsoleError
    from . import cloudkit
    try:
        if (t.repo_dir / cloudkit.MANIFEST).is_file():         # the release's own copy of the console: no git, no checkout
            cloudkit.verify(t.repo_dir, commit=t.commit)
            src = cache / "cloud-admin" / f"src-{t.commit[:12]}"      # pip builds in the folder it installs from
            shutil.rmtree(src, ignore_errors=True)
            shutil.copytree(t.repo_dir, src)
        else:
            src = fx.worktree(t.repo_dir, t.commit, cache / "cloud-admin" / f"src-{t.commit[:12]}")
    except cloudkit.KitError as e:
        raise OwnerError(str(e)) from None
    except ConsoleError as e:                         # e.g. a dirty checkout left by an earlier run: one plain line, no traceback
        raise OwnerError(str(e)) from e
    venv.parent.mkdir(parents=True, exist_ok=True)
    if venv.exists():
        shutil.rmtree(venv)
    make = [tool, "venv", "--python", "3.12", str(venv)] if kind == "uv" else [tool, "-m", "venv", str(venv)]
    pkgs = [str(Path(src) / "packages" / "contracts"), str(Path(src) / "services" / "auth"),
            "google-cloud-secret-manager", "google-cloud-datastore", "google-auth"]
    inst = ([tool, "pip", "install", "--quiet", "--python", str(py), *pkgs] if kind == "uv"
            else [str(py), "-m", "pip", "install", "--quiet", *pkgs])
    fx.say("  Installing the console's own sign-in program (a minute, once)…")
    for argv in (make, inst):
        code, err = fx.run(argv, None, None, True)
        if code != 0:
            shutil.rmtree(venv, ignore_errors=True)
            raise OwnerError("could not set up the Python environment: " + (err.strip().splitlines() or ["(no detail)"])[-1][:200])
    (venv / ".ready").write_text("ok\n")
    return py


def authenticator_label(t: Target) -> str:
    """What the authenticator app shows for this login: it says whose custodian console it opens."""
    return f"{_cap(t.archive_name)} custodian console"


def child_env(t: Target, base: dict) -> dict:
    """What the admin program reads: names and the project, never a secret value. The quota project is the console's own
    (the person owns it), which also stops google-auth's quota-project notice."""
    env = {k: v for k, v in base.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    if env.get("GOOGLE_APPLICATION_CREDENTIALS") and named_credentials(env) is None:
        env.pop("GOOGLE_APPLICATION_CREDENTIALS")    # names a missing file: google-auth would stop on it; use gcloud's login
    env.update({"SELFHOST": "1", "ACTIVE_PEPPER_ID": "p1", "SECRETS_PROJECT": t.project, "GOOGLE_CLOUD_PROJECT": t.project,
                "GOOGLE_CLOUD_QUOTA_PROJECT": t.project, "ACTIVE_PEPPER_SECRET_NAME": PEPPER_NAME,
                "SESSION_SECRET_SECRET_NAME": SESSION_NAME, "TOTP_ISSUER_NAME": authenticator_label(t),
                "PYTHONWARNINGS": "ignore::UserWarning:google.auth._default,ignore::UserWarning:google.auth._cloud_sdk"})
    return env


def admin_argv(py: Path, action: str, email: str, *, name: Optional[str], password_stdin: bool, to_clipboard: bool) -> list:
    argv = [str(py), "-m", "auth_service.admin", ACTIONS[action], email]
    if action == "create-owner" and name:
        argv.append(f"--name={name}")
    if password_stdin:
        argv.append("--password-stdin")
    if to_clipboard:
        argv.append("--to-clipboard")
    return argv


def read_password(fx: Effects) -> str:
    """Twice, with no echo, at a terminal; one line when piped. Returned, never printed."""
    if fx.is_tty():
        first = fx.getpass("  New password (typing is hidden): ")
        if fx.getpass("  Again: ") != first:
            raise OwnerError("the two passwords differ; nothing was changed")
        return first
    return fx.read_stdin_line()


def _acts_log(t: Target, action: str, email: str, outcome: str) -> None:
    try:
        with (t.data / "cloud-console-acts.jsonl").open("a") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": action,
                                "project": t.project, "email": email, "outcome": outcome}) + "\n")
    except OSError:
        pass


def execute(t: Target, action: str, email: str, *, fx: Optional[Effects] = None, cache: Optional[Path] = None,
            name: Optional[str] = None, to_clipboard: bool = False, yes: bool = False, revoke: Optional[bool] = None) -> int:
    """The whole guided run. `yes` skips only the "Go on?" question (the person read the sheet); it never skips the
    own-terminal guard of an action that asks for a password or prints a one-time key. `revoke`: True/False answers the
    closing offer without asking; None asks."""
    fx = fx or Effects()
    if action not in ACTIONS:
        raise OwnerError(f"one of: {', '.join(ACTIONS)}")
    if not re.fullmatch(r"[^@\s-][^@\s]*@[^@\s]+\.[^@\s]+", email or ""):
        raise OwnerError("that is not an email address")
    if to_clipboard and action != "reset-password":
        raise OwnerError("--to-clipboard is for reset-password only")
    if name is not None and action != "create-owner":
        raise OwnerError("--name is for create-owner only")
    if name is not None:                              # the same rule as `arann console <dep> user add --name`
        from .console import _unsafe_name
        if not name.strip() or _unsafe_name(name) or len(name) > 200:
            raise OwnerError("--name is one line of up to 200 characters, with a letter in it and no hidden or control "
                             "characters")
        name = name.strip()
    # create-owner and reset-2fa print a one-time key, and a typed password is asked for: the person's OWN terminal, always.
    # The one path an agent may run, on the person's word in chat, is reset-password --to-clipboard (nothing is printed).
    needs_terminal = action in ("create-owner", "reset-2fa") or (action == "reset-password" and not to_clipboard)
    cache = cache or (Path(os.environ.get("ARANN_HOME") or Path.home() / ".mnem-archivist").expanduser() / "_arann")
    say = fx.say
    for l in heading(t, action, email) + sheet(t, action, email):
        say(l)
    if to_clipboard:
        say("  The new password goes to your clipboard and is not printed. Nobody sees it until you paste it into your password")
        say("  manager; if something else overwrites the clipboard first, reset again. A coding agent never reads the clipboard.")
    say("")
    if needs_terminal:
        why = fx.terminal_guard(email)
        if why:
            raise OwnerError(f"{action} asks for a password or prints a one-time secret, and {why}: run it yourself, in your own "
                             f"terminal (arann cloud-console {action} {t.deployment} --email {email})"
                             + ("; or reset-password --to-clipboard, which never prints it" if action == "reset-password" else ""))
    if not yes:
        try:
            go = fx.ask("Go on? [y/N] ").strip().lower()
        except EOFError:
            go = ""
        if go not in ("y", "yes"):
            say("Stopped. Nothing was changed.")
            return 1
    say("Step 1 of 4 · The program that makes the login")
    py = ensure_environment(t, fx, cache=cache)
    say("Step 2 of 4 · Your Google login")
    had_login = fx.adc_present()
    named = named_credentials(fx.environ) is not None
    if fx.environ.get("GOOGLE_APPLICATION_CREDENTIALS") and not named:
        say("  GOOGLE_APPLICATION_CREDENTIALS names a file that is not there; it is set aside for this run.")
    try:
        if had_login:
            say("  Found on this computer; it will be used and not read by arann.")
        else:
            if not fx.which("gcloud"):
                raise OwnerError("the Google Cloud command-line tool (gcloud) is not here, and this needs your Google login: "
                                 "install it from https://cloud.google.com/sdk/docs/install, then run this again")
            say("  Not on this computer yet. Your browser opens so you can sign in to Google and allow it.")
            if fx.run(["gcloud", "auth", "application-default", "login", "--quiet"], None, None, False)[0] != 0:
                raise OwnerError("the Google login did not finish; nothing was changed")
        return _do(t, action, email, fx, py, name=name, clip=to_clipboard)
    finally:
        # whatever happened (a wrong password, a failed run), a login this run made is offered for revoking
        _offer_revoke(t, fx, had_login=had_login, named=named, revoke=revoke)


def _do(t: Target, action: str, email: str, fx: Effects, py: Path, *, name: Optional[str], clip: bool) -> int:
    say = fx.say
    secret = None
    if action in ("create-owner", "reset-password") and not clip:
        say("Step 3 of 4 · A password for the login")
        say("  Typed here, twice, with nothing shown. It goes straight to the program and is not kept anywhere.")
        secret = read_password(fx)
        if not secret:
            raise OwnerError("a password was not given; nothing was changed")
    else:
        say("Step 3 of 4 · " + ("A new password goes to your clipboard" if clip else "No password needed"))
    if action in ("create-owner", "reset-2fa"):
        say(f"  Your authenticator app will show this login as “{authenticator_label(t)}”.")
    say("Step 4 of 4 · Doing it" + ("  (what follows is shown once: write it down)" if action in ("create-owner", "reset-2fa") else ""))
    argv = admin_argv(py, action, email, name=name, password_stdin=secret is not None, to_clipboard=clip)
    code, err = fx.run(argv, child_env(t, fx.environ), None if secret is None else secret + "\n", False)
    secret = None
    shown = filter_warnings(err)
    if shown:
        sys.stderr.write(shown) if fx.say is print else say(shown.rstrip())
    _acts_log(t, action, email, "done" if code == 0 else f"failed ({code})")
    if code != 0:
        say(f"Not done: the program stopped with an error{' (above)' if shown else ''}. Nothing else was changed.")
        return 1
    say("")
    say({"create-owner": f"Done. Sign in to the console with {email}, your password and the six digits from your authenticator.",
         "reset-password": f"Done. Sign in with {email} and the new password (your authenticator is unchanged).",
         "reset-2fa": "Done. Add the new key to your authenticator; the old one no longer works.",
         "show": ""}[action])
    return 0


def _offer_revoke(t: Target, fx: Effects, *, had_login: bool, named: bool, revoke: Optional[bool]) -> None:
    if named:
        fx.say("Your Google login is a file you named (GOOGLE_APPLICATION_CREDENTIALS); arann leaves it as it is.")
        return
    if not fx.adc_present() or not fx.which("gcloud"):
        return
    default_yes = not had_login
    if revoke is None:
        fx.say("")
        q = ("Revoke the Google login on this computer now? It gives any program you run your cloud access. "
             + ("[Y/n] " if default_yes else "(It was here before this run.) [y/N] "))
        try:
            a = fx.ask(q).strip().lower()
        except EOFError:                              # no one to answer: take the default (revoke a login this run made)
            a = ""
            if not default_yes:
                fx.say("Left in place (no answer). To revoke it any time: gcloud auth application-default revoke")
                return
        revoke = (a in ("y", "yes")) if a else default_yes
    if revoke:
        code, _ = fx.run(["gcloud", "auth", "application-default", "revoke", "--quiet"], None, None, False)
        fx.say("Google login revoked." if code == 0 else
               "Could not revoke it. Do it yourself: gcloud auth application-default revoke")
    else:
        fx.say("Left in place. To revoke it any time: gcloud auth application-default revoke")
