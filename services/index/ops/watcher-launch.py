#!/usr/bin/env python3
"""Start the index watcher on a self-hosted chain node (mnem-index-push-node.service runs this; no Docker, no gcloud).

  1. takes the lock that allows one watcher on this machine, and keeps it for as long as the watcher runs;
  2. reads the runtime key from Secret Manager with the machine's own Google account, into memory;
  3. becomes push-watcher.py (exec: the same process), handing it the key through a pipe.

WHERE THE KEY IS: in this process's memory, then in a pipe, then in the watcher's memory. It is never in a file, an
argument, an environment variable, the unit or the journal. Errors here name what failed and never what was read.
"""
import base64
import fcntl
import json
import os
import re
import sys
import urllib.error
import urllib.request

METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
SECRETS = "https://secretmanager.googleapis.com/v1"
APP = os.path.dirname(os.path.realpath(__file__))      # the version itself, not the `current` link to it
PASSED = ("INDEX_URL", "MNEM_RPC", "MNEM_CUSTODIAN_SS58", "PUSH_INTERVAL", "PUSH_ONCE", "MNEM_WATCHER_RELEASE")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):               # a token must not follow a redirect to another host
        return None


_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _get(url: str, headers: dict) -> dict:
    with _OPEN.open(urllib.request.Request(url, headers=headers), timeout=20) as r:
        return json.loads(r.read(1 << 20))


def runtime_key(project: str, secret: str) -> bytes:
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", secret):
        raise SystemExit("mnem-watcher: PROJECT or RUNTIME_KEY_SECRET is not a valid name")
    what = "the machine's Google account"
    try:
        token = _get(METADATA, {"Metadata-Flavor": "Google"})["access_token"]
        what = f"the secret {secret}"
        body = _get(f"{SECRETS}/projects/{project}/secrets/{secret}/versions/latest:access",
                    {"Authorization": f"Bearer {token}"})
        words = base64.b64decode(body["payload"]["data"]).strip()
    except urllib.error.HTTPError as e:
        raise SystemExit(f"mnem-watcher: cannot read {what} (HTTP {e.code})") from None
    except Exception as e:  # noqa: BLE001 — the kind of error only, never its text
        raise SystemExit(f"mnem-watcher: cannot read {what} ({type(e).__name__})") from None
    if not re.fullmatch(rb"[a-z]+( [a-z]+)+", words) or len(words.split()) not in (12, 24):
        raise SystemExit(f"mnem-watcher: {what} does not hold recovery words")
    return words


def only_one(state_dir: str) -> int:
    """The kernel's lock on one file. It goes when the process ends, however it ends."""
    fd = os.open(os.path.join(state_dir, "lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("mnem-watcher: another watcher is already running on this machine") from None
    os.set_inheritable(fd, True)                       # the watcher holds it after the exec
    return fd


def main() -> None:
    env = os.environ
    state = env.get("STATE_DIRECTORY")
    if not state:
        raise SystemExit("mnem-watcher: start this through its service (systemctl start mnem-index-push)")
    only_one(state)
    print(f"mnem-watcher: starting release {env.get('MNEM_WATCHER_RELEASE', '(none)')}", flush=True)
    key = runtime_key(env.get("PROJECT", ""), env.get("RUNTIME_KEY_SECRET", ""))
    read_end, write_end = os.pipe()
    os.write(write_end, key)                           # far below a pipe's buffer, so this never blocks
    os.close(write_end)
    os.set_inheritable(read_end, True)
    child = {k: env[k] for k in PASSED if k in env}
    child.update(MNEM_PUSH_MNEMONIC_FD=str(read_end), PYTHONPATH=os.path.join(APP, "lib"), PYTHONUNBUFFERED="1",
                 PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=state)
    os.execve(sys.executable, [sys.executable, "-s", "-B", os.path.join(APP, "push-watcher.py"), *sys.argv[1:]], child)


if __name__ == "__main__":
    main()
