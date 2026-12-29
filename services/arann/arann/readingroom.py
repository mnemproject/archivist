"""The Reading Room on this computer: found when it is already here, otherwise its signed release is fetched, set up and
started (the first part of the checklist's last step, which ends with the person's first file in a book).

ONE ON THIS COMPUTER IS USED AS IT IS. A room that answers is never replaced, moved, stopped or started again, whoever set
it up. Only the one THIS made (`_arann/reading-room.json`, and arann's marker in its folder) is started when it is not
running. A folder in the way that arann did not make is left alone.

WHAT IS TRUSTED. The room's release record at get.mnem.com, only when its Ed25519 signature verifies (YIP-0036,
`mnem_core.release_book.verify_ed25519`) against the key pinned HERE for the line it was read from, names this product and
that line, and has not expired. The feed only says where to look. The zip is opened only under the signed size and sha256,
must be one folder `reading-room-<version>/`, and its RELEASE.json must name the signed version and source. As with the
Archivist's own setup, the Python packages its setup installs come from PyPI and are not covered by that signature.

UPDATES ARE THE ROOM'S OWN. An installed room follows its line and updates itself when the person says so, so nothing here
updates it: a version recorded here is the one that was installed.

KEYS. None is made, read or asked for here. The person makes this computer's key on the room's own Join page.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import socket
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from . import backends, feed, zipinstall as zi

PRODUCT = "reading-room"
REPO_PRODUCT = "mnem-reading-room"
BASE = "https://get.mnem.com/reading-room"
#: the room's own pins (readingroom/updates.py PUBLIC_KEYS), and the order they are tried in: a line with no release yet
#: answers 404, and the next one is read
PUBLIC_KEYS = {
    "stable": "9c1bb9efa861b8c3fec826326ed8ddb8ff5cf4f838e4ea656cedc866b3d834a2",
    "nightly": "abfe1a37a7744464812e0a2abd69c093fd56fba50c863f10b95c36e3e467ee08",
}
LINES = ("stable", "nightly")
#: the room's own port, then the one a second room on a developer's Mac runs on
PORTS = (8377, 8378)
LABEL = "com.mnem.reading-room"
FACT = "reading_room"
START_WAIT = 90.0
_VERSION = re.compile(r"(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})")
_COMMIT = re.compile(r"[0-9a-f]{40}")
#: what the room needs signed beyond the fields every release signs: without a signed expiry an old record never ages
_SIGNED = ("expires_at",)


class RoomError(RuntimeError):
    """A plain sentence: what stopped, that nothing else changed, and what to do."""


MAKES = ("The Reading Room, a program on this computer that opens in your browser. One that is already running here is used as it is",
         "Otherwise a folder named reading-room in your home folder, and a login item that starts it when you sign in")


class Step:
    """`Seams.room`: what stands behind the reading-room row."""

    def __init__(self, room: Optional[Callable[[Path], "Room"]] = None):
        self._room = room or Room

    def url(self, a: Any) -> Optional[str]:
        """Where it was seen running, from this archive's records: quick, and nothing is asked."""
        said = (a.records.read()["facts"] or {}).get(FACT)
        url = said.get("url") if isinstance(said, dict) else None
        return url if isinstance(url, str) and url in {f"http://127.0.0.1:{p}" for p in PORTS} else None

    def install(self, a: Any, say: Callable[[str], None]) -> dict:
        return self._room(Path(a.data).parents[1]).ready(say)

    def look(self, a: Any) -> tuple:
        """Does it answer now? Asked of this computer only."""
        url = self.url(a)
        up = bool(url) and _health(int(url.rsplit(":", 1)[1])) is not None        # its own port, whatever else runs here
        return up, f"{url} " + ("answered" if up else "does not answer")

    def first_steps(self, a: Any) -> Optional[str]:
        """Where the chat goes through the first steps with them. By the chain, as this archive may have another name in the
        room, and the room sends them to join first when they have not."""
        url, chain = self.url(a), (a.founding or {}).get("genesis")
        return f"{url}/first-steps?genesis={chain}" if url and re.fullmatch(r"0x[0-9a-f]{64}", str(chain)) else None

    def seen(self, a: Any) -> list:
        """The first steps this computer's Reading Room says are done in THIS archive, by its chain and never by its name.
        [] when it cannot say: a step is then only not ticked by itself."""
        url, chain = self.url(a), a.founding.get("genesis")
        if not url or not isinstance(chain, str) or not re.fullmatch(r"0x[0-9a-f]{64}", chain):
            return []
        got = _ask(int(url.rsplit(":", 1)[1]), f"/api/first-steps?genesis={chain}", 5.0)
        done = got.get("done") if isinstance(got, dict) and got.get("genesis") == chain else None
        return [x for x in done if isinstance(x, str)] if isinstance(done, list) else []


# ---- one that is here already ----------------------------------------------------------------------------------------

def _ask(port: int, path: str, timeout: float) -> Any:
    """The JSON this computer's `port` answers with, or None. Only 127.0.0.1 is asked."""
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", path)
        r = c.getresponse()
        return json.loads(r.read(65536)) if r.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        c.close()


def _health(port: int, timeout: float = 2.0) -> Optional[dict]:
    """`{url, version}` when a Reading Room answers on this computer's `port`, else None."""
    body = _ask(port, "/healthz", timeout)
    # `line` and `commit` beside `ok`: the room's own shape, so another program's health page is not taken for one
    if not isinstance(body, dict) or body.get("ok") is not True or not {"version", "line", "commit"} <= set(body):
        return None
    return {"url": f"http://127.0.0.1:{port}", "version": str(body["version"])[:40]}


def _taken(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(2.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def running(health: Callable[[int], Optional[dict]] = _health) -> Optional[dict]:
    return next((h for h in (health(p) for p in PORTS) if h), None)


# ---- the signed release ----------------------------------------------------------------------------------------------

def _record(url: str, read: Callable[[str], bytes]) -> Optional[bytes]:
    """The line's newest record, or None when the line has none yet. Anything else that fails is an error, never "none"."""
    from urllib.error import HTTPError
    try:
        return read(url)
    except FileNotFoundError:
        return None
    except HTTPError as e:
        if e.code == 404:
            return None
        raise RoomError(f"get.mnem.com answered {e.code} for the Reading Room's release. {zi.UNCHANGED}. Try again later") from None
    except (OSError, feed.FeedError) as e:
        raise RoomError(f"The Reading Room's release could not be looked up ({type(e).__name__}). {zi.UNCHANGED}. Check the "
                        f"internet connection and try again") from None


def verified(raw: bytes, line: str, *, keys: Optional[Mapping[str, str]] = None, now: Optional[datetime] = None) -> dict:
    """`{version, commit, name, size, sha256, day}` from a record whose signature holds. Every value here was signed."""
    from mnem_core import release_book as rb
    bad = f"so it was not used. {zi.UNCHANGED}. Try again later; if it happens again, tell the Archivist's makers"
    try:
        rec = rb.load_record(raw)
    except ValueError:
        raise RoomError(f"The Reading Room's release description cannot be read, {bad}") from None
    signed = rec.get("signed_fields")
    if not rb.verify_ed25519(rec, (PUBLIC_KEYS if keys is None else keys)[line]) \
            or not isinstance(signed, (list, tuple)) or any(k not in signed or k not in rec for k in _SIGNED):
        raise RoomError(f"The Reading Room's release is not signed by its makers' key, {bad}")
    version, commit = rec.get("version"), rec.get("source_revision")
    if rec.get("product") != PRODUCT or rec.get("channel") != line or not isinstance(version, str) \
            or not _VERSION.fullmatch(version) or not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise RoomError(f"The signed release is not a Reading Room of the {line} line, {bad}")
    try:
        when = {k: datetime.fromisoformat(rec[k].replace("Z", "+00:00")).astimezone(timezone.utc)
                for k in ("released_at", "expires_at")}
    except (KeyError, AttributeError, ValueError, OverflowError):
        raise RoomError(f"The signed release does not say when it was made, {bad}") from None
    if when["expires_at"] <= (now or datetime.now(timezone.utc)):
        raise RoomError(f"The Reading Room release at get.mnem.com is out of date (it was good until {when['expires_at']:%d %B %Y}), {bad}")
    name = f"{PRODUCT}-{version}.zip"
    arts = [x for x in rec.get("artifacts") or [] if isinstance(x, dict) and x.get("name") == name]
    art = arts[0] if len(arts) == 1 else {}
    size, sha = art.get("size"), art.get("sha256")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= zi.MAX_ZIP \
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise RoomError(f"The signed release does not name one {name} with its size and sha256, {bad}")
    return {"line": line, "version": version, "commit": commit, "name": name, "size": size, "sha256": sha,
            "day": f"{when['released_at']:%Y-%m/%d}"}


def newest(*, base: str = BASE, read: Optional[Callable[[str], bytes]] = None, keys: Optional[Mapping[str, str]] = None,
           now: Optional[datetime] = None) -> dict:
    for line in LINES:
        raw = _record(f"{base}/{line}/latest.json", read or feed.fetch)
        if raw is not None:
            rel = verified(raw, line, keys=keys, now=now)
            return {**rel, "url": f"{base}/{line}/{rel['day']}/{rel['name']}"}
    raise RoomError(f"No Reading Room release is published yet. {zi.UNCHANGED}. Try again later")


# ---- the one this computer was given -----------------------------------------------------------------------------------

class Room:
    """The Reading Room this Archivist set up on this computer. One per computer, whatever archives it holds."""

    def __init__(self, home: Path, *, at: Optional[Path] = None, health: Callable[[int], Optional[dict]] = _health,
                 backend: Optional[Any] = None, sleep: Callable[[float], None] = time.sleep,
                 taken: Optional[Callable[[int], bool]] = None):
        self.state = Path(home) / "_arann" / "reading-room.json"
        self.at = at or Path.home() / PRODUCT
        self.health, self.sleep, self._backend, self.taken = health, sleep, backend, taken or _taken

    def record(self) -> Optional[dict]:
        """What this set up, while its folder still says so."""
        try:
            said = json.loads(self.state.read_text(encoding="utf-8"))
            folder = Path(said["folder"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return said if self._finished(folder) else None

    def _finished(self, folder: Path) -> bool:
        mk = zi._marker(folder)
        return bool(mk) and mk.get("finished") is True and self.program(folder).exists()

    def _adopt(self) -> Optional[dict]:
        """The folder arann finished, when its record is not here: a stop between the two, or another ARANN_HOME."""
        if not self._finished(self.at):
            return None
        try:
            rel = json.loads((self.at / "RELEASE.json").read_text(encoding="utf-8"))
            if rel["product"] != REPO_PRODUCT:
                return None
            return self._keep({"version": rel["version"], "commit": rel["source_commit"], "line": None})
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _keep(self, rel: Mapping) -> dict:
        said = {"folder": str(self.at), "version": rel["version"], "commit": rel["commit"], "line": rel["line"],
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        zi._write(self.state, said)
        return said

    @staticmethod
    def program(folder: Path) -> Path:
        return Path(folder) / ".venv" / "bin" / "readingroom"

    def ready(self, say: Callable[[str], None], *, fetch: Optional[Callable[..., dict]] = None,
              setup: Callable[..., None] = zi.run_setup, download: Callable[..., bytes] = zi.download) -> dict:
        """`{url, version, ours}`: a Reading Room that answers on this computer. Safe to run again after any stop."""
        up = running(self.health)
        if up:
            say(f"a Reading Room is already running on this computer, version {up['version']}")
            return {**up, "ours": bool(self.record())}
        with self._alone():
            said = self.record() or self._adopt()
            if said is None:
                said = self._install(say, fetch or newest, setup, download)
            return {**self._start(said, say), "ours": True}

    @contextmanager
    def _alone(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state.with_name("reading-room.lock"), "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RoomError("The Reading Room is already being set up on this computer. Wait for that to finish") from None
            yield

    def _install(self, say, fetch, setup, download) -> dict:
        folder = self.at
        if zi._half_made(folder):
            say("removing a setup that was cut off")
            zi._remove_half_made(folder)                      # its marker goes last, so a cut here can be finished
        elif folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir()):
            folder.rmdir()                                    # empty: nothing of anybody's is in it
        if folder.is_symlink() or folder.exists():
            raise RoomError(f"{folder} is already there and the Archivist did not make it, so it was left alone. If it is a "
                            f"Reading Room, start it and try again. If not, move or rename it, then try again")
        rel = fetch()
        say(f"downloading the Reading Room {rel['version']}")
        try:
            files = zi.open_zip(download(rel["url"], rel), product=REPO_PRODUCT, version=rel["version"], commit=rel["commit"],
                                folder=PRODUCT, setup="setup.sh")
            say("the download is the one its makers signed. Setting it up, which takes a few minutes")
            zi.unpack(files, folder, {"schema": zi.MARK_SCHEMA, "token": secrets.token_hex(8), "folder": folder.name,
                                      "finished": False, "about": "arann made this folder for the Reading Room"})
            base = Path(getattr(sys, "_base_executable", None) or sys.executable).parent
            setup(folder, self.state.with_name("reading-room-setup.log"), "setup.sh",
                  PATH=os.pathsep.join([str(base), os.environ.get("PATH", "/usr/bin:/bin")]))
        except zi.ZipInstallError as e:
            if zi._half_made(folder):                         # it was the setup: the raw reason is for the details
                say(str(e))
                raise RoomError("The Reading Room was downloaded but could not be set up. Check the internet connection and "
                                "try again") from None
            raise RoomError(str(e)) from None
        if not self.program(folder).exists():
            raise RoomError(f"The Reading Room was set up but has no program to start ({self.program(folder)}). Try again")
        zi._finish(folder)
        return self._keep(rel)

    def _start(self, said: dict, say) -> dict:
        if self.taken(PORTS[0]):                              # it would be started again and again, and never answer
            raise RoomError(f"Another program on this computer is using port {PORTS[0]}, which the Reading Room needs, or the "
                            f"Reading Room is slow to answer. Wait a minute and try again. If it says this again, close that "
                            f"program first")
        say("starting the Reading Room. It starts by itself when you sign in to this computer")
        log = self.state.with_name("reading-room.log")
        env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "USER", "TMPDIR") if os.environ.get(k)}
        env["ARANN_HOME"] = str(self.state.parent.parent)
        arann = zi.arann_of(zi.current_root())
        if arann.exists():
            env["MNEM_ARANN"] = str(arann)
        try:
            (self._backend or backends.resident_backend()).start(
                LABEL, [str(self.program(Path(said["folder"]))), "serve", "--port", str(PORTS[0])], env, log)
        except backends.BackendError as e:
            raise RoomError(f"The Reading Room is set up in {said['folder']} but did not start ({e})") from None
        waited = 0.0
        while waited <= START_WAIT:
            up = self.health(PORTS[0])
            if up:
                return up
            self.sleep(1.0)
            waited += 1.0
        raise RoomError(f"The Reading Room is set up in {said['folder']} but does not answer yet. Try again in a minute. Its log is {log}")
