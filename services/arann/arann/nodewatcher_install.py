"""What runs ON the chain node, as root, to install, update or roll back the index watcher (`nodewatcher.py` sends it).

Standard library only, Python 3.11 (Debian 12). `nodewatcher` sends this file's own text and its settings as two
base64 words, so no value is ever read by a shell. It holds no key and never asks for one: the watcher's own launcher
reads it, as another user.

    /opt/mnem-watcher/versions/<sha256>/    one unpacked bundle, never changed after
    /opt/mnem-watcher/releases/<id>/        `app` -> its version, and `env`: a version WITH its settings
    /opt/mnem-watcher/current               -> the release that runs
    /opt/mnem-watcher/good                  -> the last release that finished a cycle: where a failure goes back to
    /opt/mnem-watcher/previous              -> the good one before it, kept on disk

A release is new when the bundle OR a setting is new, so both go back together. Every link is replaced in one rename.
Run again with the same values it changes nothing. Interrupted anywhere, the next run finishes or goes back.
"""
import base64
import fcntl
import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

UNIT = "mnem-index-push.service"
UNIT_FILE = "mnem-index-push-node.service"           # its name inside a bundle
MARK = "# mnem-watcher, written by arann"            # the unit's first line: what this may replace
USER = "mnem-watcher"
FORMAT = "mnem-watcher-bundle/1"
RESULT = "arann-node-watcher: "
METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
MAX_BUNDLE = 300 << 20
MAX_UNPACKED = 1500 << 20
WAIT = 240

SHA = r"[0-9a-f]{64}"
SOURCE = r"gs://[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]/watcher"
_SS58 = r"5[1-9A-HJ-NP-Za-km-z]{47}"
#: every setting there is, and all it may hold. None can carry a space, a quote, a `$`, a `%` or a new line
SETTINGS = {
    "INDEX_URL": r"https://[a-z0-9.-]{1,253}",
    "MNEM_CUSTODIAN_SS58": rf"{_SS58}(,{_SS58}){{0,7}}",
    "MNEM_RPC": r"ws://127\.0\.0\.1:[0-9]{2,5}",
    "PUSH_INTERVAL": r"[1-9][0-9]{0,2}",
    "RUNTIME_KEY_SECRET": r"session-runtime-key",
    "PROJECT": r"[a-z][a-z0-9-]{4,28}[a-z0-9]",
}


class Refused(Exception):
    """Nothing about the running watcher was changed; the message says why."""


def check(wanted):
    """The one check of what is asked for; `nodewatcher` runs it before sending and the node runs it again."""
    if not isinstance(wanted, dict) or set(wanted) != {"bundle", "source", "env"}:
        raise Refused("the request is not a bundle, where it is, and its settings")
    for name, pattern in (("bundle", SHA), ("source", SOURCE)):
        if not isinstance(wanted[name], str) or not re.fullmatch(pattern, wanted[name]):
            raise Refused(f"the {name} is not valid")
    env = wanted["env"]
    if not isinstance(env, dict) or set(env) != set(SETTINGS):
        raise Refused(f"the settings must be exactly {', '.join(sorted(SETTINGS))}")
    for name, pattern in SETTINGS.items():
        if not isinstance(env[name], str) or not re.fullmatch(pattern, env[name]):
            raise Refused(f"the setting {name} is not valid")
    return wanted


def scrub(text):
    """The watcher prints no key. This is the second line: before a journal line leaves the node, anything shaped like
    recovery words, a seed or a Google token goes, and so do control characters."""
    text = re.sub(r"[^\x20-\x7e\n]", "?", text)
    text = re.sub(r"\b[a-z]{3,8}(?:[ ,]+[a-z]{3,8}){11,}\b", "[removed]", text)
    text = re.sub(r"\b(?:0x)?[0-9a-fA-F]{64,}\b", "[removed]", text)
    return re.sub(r"\bya29\.[\w.-]+", "[removed]", text)


def say(text):
    try:
        print(text, flush=True)
    except OSError:                                   # the connection went: finish the work, do not stop halfway
        pass


def _run(argv):
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    return p.returncode, p.stdout.decode("utf-8", "replace")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):              # a token must not follow a redirect to another host
        return None


def _open(url, headers):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(urllib.request.Request(url, headers=headers), timeout=60)


class Node:
    def __init__(self, root="/opt/mnem-watcher", units="/etc/systemd/system", proc="/proc", run=_run, open_url=_open,
                 sleep=time.sleep, clock=time.monotonic, machine=None, wait=WAIT):
        self.root, self.units, self.proc = root, units, proc
        self.run, self.open_url, self.sleep, self.clock, self.wait = run, open_url, sleep, clock, wait
        self.machine = machine or (f"{sys.version_info[0]}.{sys.version_info[1]}", os.uname().machine)

    # ---- small things --------------------------------------------------------------------------------
    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def must(self, *argv):
        rc, out = self.run(list(argv))
        if rc != 0:
            raise RuntimeError(f"`{' '.join(argv[:3])}` failed: {scrub(out).strip()[-300:]}")
        return out

    def release_at(self, link):
        """The release id a link names, when that release is whole; else None."""
        try:
            rid = os.path.basename(os.readlink(self.path(link)))
        except OSError:
            return None
        whole = re.fullmatch(r"[0-9a-f]{16}", rid) and os.path.isfile(self.path("releases", rid, "env")) \
            and os.path.isfile(self.path("releases", rid, "app", UNIT_FILE))
        return rid if whole else None

    def point(self, link, rid):
        tmp = self.path(f".{link}.new")
        if os.path.lexists(tmp):
            os.unlink(tmp)
        os.symlink(os.path.join("releases", rid), tmp)
        os.replace(tmp, self.path(link))

    def write(self, path, text):
        tmp = path + ".arann-new"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    # ---- the version ---------------------------------------------------------------------------------
    def download(self, source, sha, dest):
        """The object named by its own sha256, into `dest`. Refused unless its bytes have exactly that sha256."""
        bucket, prefix = source[len("gs://"):].split("/", 1)
        name = urllib.parse.quote(f"{prefix}/{sha}.tar.gz", safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{name}?alt=media"
        why = ""
        for attempt in range(6):
            if attempt:
                self.sleep(5)
            try:
                with self.open_url(METADATA, {"Metadata-Flavor": "Google"}) as r:
                    token = json.loads(r.read())["access_token"]
                h, size = hashlib.sha256(), 0
                with self.open_url(url, {"Authorization": f"Bearer {token}"}) as r, open(dest, "wb") as f:
                    while chunk := r.read(1 << 20):
                        size += len(chunk)
                        if size > MAX_BUNDLE:
                            raise Refused("the bundle is larger than any watcher; nothing was installed")
                        h.update(chunk)
                        f.write(chunk)
            except urllib.error.HTTPError as e:
                why = f"HTTP {e.code}"
                if e.code in (401, 403, 404):
                    break
                continue
            except (OSError, ValueError, KeyError) as e:
                why = type(e).__name__
                continue
            if h.hexdigest() != sha:
                raise Refused(f"the bundle's sha256 is {h.hexdigest()}, not {sha}; nothing was installed")
            return
        raise Refused(f"cannot download the bundle from {source} ({why}); nothing was installed")

    def unpack(self, bundle, dest):
        total = 0
        with tarfile.open(bundle, "r:gz") as tar:
            for m in tar:
                parts = m.name.split("/")
                if m.name.startswith("/") or any(p in ("", ".", "..") for p in parts) \
                        or not (m.isreg() or m.isdir()):
                    raise Refused(f"the bundle holds {m.name[:80]!r}, which is not a plain file inside it")
                target = os.path.join(dest, *parts)
                if m.isdir():
                    os.makedirs(target, mode=0o755, exist_ok=True)
                    continue
                total += m.size
                if total > MAX_UNPACKED:
                    raise Refused("the bundle unpacks to more than any watcher; nothing was installed")
                os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
                with open(target, "xb") as f:
                    shutil.copyfileobj(tar.extractfile(m), f)
                os.chmod(target, 0o644)
        try:
            with open(os.path.join(dest, "MANIFEST.json"), encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, ValueError):
            manifest = {}
        if manifest.get("format") != FORMAT or (manifest.get("python"), manifest.get("machine")) != self.machine:
            raise Refused(f"the bundle is not a watcher for this machine (Python {self.machine[0]}, "
                          f"{self.machine[1]}); nothing was installed")
        with open(os.path.join(dest, UNIT_FILE), encoding="utf-8") as f:
            if not f.readline().startswith(MARK):
                raise Refused("the bundle's service file is not arann's; nothing was installed")

    def add_version(self, source, sha):
        """Unpacked under another name and renamed when whole, so versions/<sha256> is all there or not there."""
        if os.path.isdir(self.path("versions", sha)):
            return
        work = tempfile.mkdtemp(prefix=".new-", dir=self.path("versions"))
        try:
            self.download(source, sha, os.path.join(work, "bundle"))
            tree = os.path.join(work, "tree")
            os.mkdir(tree, 0o755)
            try:
                self.unpack(os.path.join(work, "bundle"), tree)
            except (tarfile.TarError, OSError, EOFError) as e:
                raise Refused(f"the bundle does not unpack ({type(e).__name__}); nothing was installed") from None
            os.sync()
            os.rename(tree, self.path("versions", sha))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def add_release(self, sha, env):
        lines = "".join(f"{k}={env[k]}\n" for k in sorted(env))
        rid = hashlib.sha256(f"{sha}\n{lines}".encode()).hexdigest()[:16]
        dest = self.path("releases", rid)
        if not os.path.isdir(dest):
            work = tempfile.mkdtemp(prefix=".new-", dir=self.path("releases"))
            os.chmod(work, 0o755)
            os.symlink(os.path.join("..", "..", "versions", sha), os.path.join(work, "app"))
            self.write(os.path.join(work, "env"), lines + f"MNEM_WATCHER_RELEASE={rid}\n")
            os.sync()
            os.rename(work, dest)
        return rid

    # ---- the service ---------------------------------------------------------------------------------
    def unit_text(self, rid):
        with open(self.path("releases", rid, "app", UNIT_FILE), encoding="utf-8") as f:
            return f.read()

    def installed_unit(self):
        try:
            with open(os.path.join(self.units, UNIT), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def state(self):
        out = self.run(["systemctl", "show", UNIT, "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p",
                        "InvocationID", "-p", "UnitFileState"])[1]
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def log(self, st, lines=40):
        """The last lines of THIS start of the service, so an earlier version's `cycle ok` never counts."""
        run_id = st.get("InvocationID", "")
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            return ""
        rc, out = self.run(["journalctl", f"_SYSTEMD_INVOCATION_ID={run_id}", "-o", "cat", "--no-pager", "-q", "-n",
                            str(lines)])
        return out if rc == 0 else ""

    def healthy(self, rid):
        """The one process of the service is this release, and its latest cycle went through."""
        st = self.state()
        if (st.get("ActiveState"), st.get("SubState")) != ("active", "running"):
            return False
        try:
            with open(os.path.join(self.proc, st["MainPID"], "environ"), "rb") as f:
                if f"MNEM_WATCHER_RELEASE={rid}".encode() not in f.read().split(b"\0"):
                    return False
        except (OSError, KeyError):
            return False
        cycles = [line for line in self.log(st).splitlines() if line.startswith("cycle ")]
        return bool(cycles) and cycles[-1].startswith("cycle ok")

    def wait_healthy(self, rid):
        end = self.clock() + self.wait
        while True:
            if self.healthy(rid):
                return True
            if self.clock() >= end:
                return False
            self.sleep(3)

    def start(self, rid):
        """Make `rid` the one that runs. systemd stops the old process before it starts the new one."""
        self.write(os.path.join(self.units, UNIT), self.unit_text(rid))
        self.point("current", rid)
        self.must("systemctl", "daemon-reload")
        self.must("systemctl", "enable", UNIT)
        self.must("systemctl", "restart", UNIT)

    def tail(self):
        """Why it did not start: the service's last lines across its restarts, scrubbed."""
        rc, out = self.run(["journalctl", "-u", UNIT, "-o", "cat", "--no-pager", "-q", "-n", "15"])
        return scrub(out).strip()[-2000:] if rc == 0 else ""

    def ensure_user(self):
        try:
            pwd.getpwnam(USER)
        except KeyError:
            self.must("useradd", "--system", "--user-group", "--no-create-home", "--home-dir", "/nonexistent",
                      "--shell", "/usr/sbin/nologin", USER)

    def prune(self):
        """Keep what runs, what is good and the good one before it."""
        keep = {self.release_at(link) for link in ("current", "good", "previous")} - {None}
        versions = {os.path.basename(os.readlink(self.path("releases", r, "app"))) for r in keep}
        for folder, kept in (("releases", keep), ("versions", versions)):
            for name in os.listdir(self.path(folder)):
                if name not in kept:
                    shutil.rmtree(self.path(folder, name), ignore_errors=True)

    # ---- the whole step --------------------------------------------------------------------------------
    def apply(self, wanted):
        check(wanted)
        unit = self.installed_unit()
        if unit is not None and not unit.startswith(MARK):
            raise Refused(f"{UNIT} is already on this machine and arann did not write it. Two watchers must not run: "
                          f"remove that one first")
        os.makedirs(self.root, mode=0o755, exist_ok=True)
        for d in ("versions", "releases"):
            os.makedirs(self.path(d), mode=0o755, exist_ok=True)
        sha = wanted["bundle"]
        self.add_version(wanted["source"], sha)
        rid = self.add_release(sha, wanted["env"])
        good = self.release_at("good")

        if self.release_at("current") == rid and unit == self.unit_text(rid) \
                and self.state().get("UnitFileState") == "enabled" and self.healthy(rid):
            if good != rid:                           # an earlier run was cut off after the start
                self.settle(rid, good)
            return {"result": "unchanged", "release": rid, "bundle": sha}

        self.ensure_user()
        error = ""
        try:
            self.start(rid)
            ok = self.wait_healthy(rid)
        except Exception as e:  # noqa: BLE001 — whatever it was, the previous one goes back
            ok, error = False, f"{type(e).__name__}: {scrub(str(e))}"
        if ok:
            self.settle(rid, good)
            return {"result": "running", "release": rid, "bundle": sha}

        failed = {"release": rid, "bundle": sha, "error": error, "log": self.tail()}
        if good == rid:                               # the version that worked before: there is nothing to go back to
            return {"result": "not-working", **failed}
        if good is None:
            self.run(["systemctl", "disable", "--now", UNIT])
            for path in (os.path.join(self.units, UNIT), self.path("current")):
                if os.path.lexists(path):
                    os.unlink(path)
            self.run(["systemctl", "daemon-reload"])
            self.prune()
            return {"result": "stopped", **failed}
        back = os.path.basename(os.readlink(self.path("releases", good, "app")))
        try:
            self.start(good)
            works = self.wait_healthy(good)
        except Exception as e:  # noqa: BLE001
            works, failed["error"] = False, (error + f"; going back: {type(e).__name__}: {scrub(str(e))}").strip("; ")
        self.prune()
        return {"result": "went-back", "back_to": good, "back_to_bundle": back, "back_works": works, **failed}

    def settle(self, rid, good):
        if good is not None and good != rid:
            self.point("previous", good)
        self.point("good", rid)
        self.prune()


def main(argv):
    os.umask(0o022)
    if os.geteuid() != 0:
        say(RESULT + json.dumps({"result": "refused", "error": "this must run as root on the node"}))
        return 1
    try:
        wanted = json.loads(base64.b64decode(argv[0], validate=True))
        lock = os.open("/run/arann-node-watcher.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("another arann is installing the watcher on this machine right now") from None
        out = Node().apply(wanted)
    except Refused as e:
        out = {"result": "refused", "error": str(e)}
    except Exception as e:  # noqa: BLE001 — said, never a bare traceback
        out = {"result": "error", "error": f"{type(e).__name__}: {scrub(str(e))}"}
    say(RESULT + json.dumps(out))
    return 0 if out["result"] in ("running", "unchanged") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[2:]))                      # argv[1] is this file's own text (nodewatcher.remote_command)
