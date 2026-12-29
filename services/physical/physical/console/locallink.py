"""The one-time local link: how `arann ui` opens the page signed in, with no wallet and no archive yet.

Whoever can write in this person's own console folder (mode 0700) is this person, or a program they run. So:

1. `arann ui` makes a random token and leaves only its SHA-256, the port and an expiry in `<console>/local-link/`.
2. It opens the browser on `http://127.0.0.1:<port>/signin/local#<token>`. The part after `#` never leaves the
   browser: it is in no request, no log and no Referer. The browser is handed a private file that goes to that
   address, because an address on a command line can be read by every user of the computer.
3. The page takes the token out of the address bar at once and posts it back (same origin, form token). The server
   takes the record away BEFORE it checks it, so a link works once, whatever the outcome.

What the link opens is a LOCAL session (signin.py). It may confirm an act marked `local_ok` (install, update, go back,
new deployment) and nothing else: `SignIn.who()` answers None for it, so sudo and every wallet act refuse it.

`alive`: before anything is opened, `arann ui` asks the program on the port to prove it can read this same folder, so
the link is never handed to something else that happens to listen there. The answer also says which code that program
runs, so that a page from before an update is started again.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from typing import Callable, Optional

TTL = 120.0
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
NONCE = re.compile(r"[0-9a-f]{32}")


def _folder(console_dir: str) -> str:
    os.makedirs(console_dir, mode=0o700, exist_ok=True)
    d = os.path.join(console_dir, "local-link")
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise OSError(f"{d} is not this user's own folder")
    os.chmod(d, 0o700)
    return d


def _write_private(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _read_private(path: str) -> Optional[str]:
    """The file's text, only when it is this user's own regular file that nobody else can open."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    with os.fdopen(fd, encoding="utf-8") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            return None
        return f.read(4096)


def _record(d: str, token: str) -> str:
    return os.path.join(d, hashlib.sha256(token.encode()).hexdigest() + ".json")


def sweep(console_dir: str, now: float) -> None:
    """Take away what an unused link left behind."""
    d = _folder(console_dir)
    for name in os.listdir(d):
        if name.startswith("page-"):
            continue                           # a running page's own key
        p = os.path.join(d, name)
        try:
            if now - os.lstat(p).st_mtime > TTL:
                os.unlink(p)
        except OSError:
            continue


def mint(console_dir: str, port: int, *, clock: Callable[[], float]) -> str:
    d = _folder(console_dir)
    sweep(console_dir, clock())
    token = secrets.token_urlsafe(32)
    _write_private(_record(d, token), json.dumps({"port": port, "expires": clock() + TTL}))
    return token


def url(port: int, token: str) -> str:
    return f"http://127.0.0.1:{port}/signin/local#{token}"


def opener(console_dir: str, port: int, token: str) -> str:
    """The private file the browser opens. It holds the link, so the caller removes it once it has been used."""
    path = os.path.join(_folder(console_dir), f"open-{secrets.token_hex(8)}.html")
    u = url(port, token)                       # a number and URL-safe letters: nothing to escape
    _write_private(path, "<!doctype html><meta charset=\"utf-8\"><title>Opening the Archivist</title>"
                         f"<script>location.replace({json.dumps(u)})</script>"
                         f"<p><a href=\"{u}\">Open the Archivist</a></p>")
    return path


def waiting(console_dir: str, token: str) -> bool:
    return os.path.exists(_record(_folder(console_dir), token))


def consume(console_dir: str, port: int, token: str, *, clock: Callable[[], float]) -> bool:
    """True once for a live link. The record is renamed away first: of two tries, one finds it."""
    if not _TOKEN.fullmatch(token or ""):
        return False
    d = _folder(console_dir)
    taken = os.path.join(d, f"used-{secrets.token_hex(8)}")
    try:
        os.rename(_record(d, token), taken)
    except OSError:
        return False
    try:
        rec = json.loads(_read_private(taken) or "null")
    except ValueError:
        rec = None
    finally:
        os.unlink(taken)
    if not isinstance(rec, dict) or rec.get("port") != port or not isinstance(rec.get("expires"), (int, float)):
        return False
    return 0 < rec["expires"] - clock() <= TTL


# ── is the program on that port this person's Archivist page? ─────────────────────────────────────────────

def _key_path(console_dir: str, port: int) -> str:
    return os.path.join(_folder(console_dir), f"page-{port}.key")


def write_key(console_dir: str, port: int) -> str:
    """Made once by the server that holds the port, after it has bound it."""
    path, key = _key_path(console_dir, port), secrets.token_hex(32)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    _write_private(path, key)
    return key


def read_key(console_dir: str, port: int) -> Optional[str]:
    return _read_private(_key_path(console_dir, port))


def code_version() -> str:
    """Which code this is: a hash of the page's own files as they are on disk now. A server takes it when it starts;
    `arann ui` takes it again, so a page from before an update is known as one."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))                       # physical/
    start = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(here))), "ops", "console.py")
    files = [os.path.join(d, n) for d, _, names in os.walk(here) for n in names if n.endswith((".py", ".js", ".css", ".json"))]
    h = hashlib.sha256()
    for path in sorted([*files, start]):
        try:
            with open(path, "rb") as f:  # ship-closure: optional (the page's own shipped files, found by walking its folder)
                body = f.read()
        except OSError:
            continue
        h.update(f"{os.path.basename(path)} {len(body)}\n".encode() + body)
    return h.hexdigest()


def alive(key: str, port: int, nonce: str, facts: dict) -> dict:
    """The page's answer to `arann ui`: `facts` (its code, whether it is busy, whether `arann ui` started it, its process
    id) and the proof, which covers all of them and the port."""
    said = {k: facts.get(k) for k in ("version", "busy", "by_ui", "pid")}
    text = f"archivist-page alive {port} {nonce} " + json.dumps(said, sort_keys=True)
    return {"service": "archivist-page", **said, "proof": hmac.new(key.encode(), text.encode(), hashlib.sha256).hexdigest()}


def is_alive(key: str, port: int, nonce: str, got: object) -> bool:
    return isinstance(got, dict) and isinstance(got.get("proof"), str) and hmac.compare_digest(
        got["proof"].encode(), alive(key, port, nonce, got)["proof"].encode())
