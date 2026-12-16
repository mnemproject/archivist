"""Publish the console's names over mDNS while it runs (docs/local-custodian-plan.md, L0):

    archivist.local   the console itself          http://archivist.local:8000
    intake.local      the archives' local intakes http://intake.local:8000/join/<archive>?invite=…

The same way the Reading Room publishes `<archive>.local` (readingroom/mdns.py): one child process per name,
using the system's own responder, each naming 127.0.0.1:

    macOS   dns-sd -P <name> _http._tcp local <port> <name>.local 127.0.0.1      (Bonjour)
    Linux   avahi-publish -a -R <name>.local 127.0.0.1                           (Avahi)

127.0.0.1 only: on this machine the name reaches the console; on any other device it names that device's own
loopback, so nothing is served beyond this computer. No admin rights are needed; the names go when the console
stops. Without a responder the console still serves the names, a browser just cannot find them."""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from typing import Callable, Iterable, Optional

ADDRESS = "127.0.0.1"
NAMES = ("archivist", "intake")


def command(name: str, port: int) -> Optional[list]:
    if sys.platform == "darwin" and shutil.which("dns-sd"):
        return ["dns-sd", "-P", name, "_http._tcp", "local", str(port), f"{name}.local", ADDRESS]
    if shutil.which("avahi-publish"):
        return ["avahi-publish", "-a", "-R", f"{name}.local", ADDRESS]
    return None


class Publisher:
    """One responder process per name; `publish(names)` starts them, `stop()` ends them."""

    def __init__(self, port: int, *, spawn: Callable = None, command_for: Callable = command):
        self.port = port
        self._spawn = spawn or (lambda argv: subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                                              stdout=subprocess.DEVNULL,
                                                              stderr=subprocess.DEVNULL))
        self._command_for = command_for
        self._procs: dict = {}
        self._lock = threading.Lock()
        self.unavailable = False

    def publish(self, names: Iterable[str] = NAMES) -> list[str]:
        with self._lock:
            for n in names:
                p = self._procs.get(n)
                if p is not None and p.poll() is None:
                    continue
                argv = self._command_for(n, self.port)
                if argv is None:
                    self.unavailable = True
                    continue
                self._procs[n] = self._spawn(argv)
            return sorted(n for n, p in self._procs.items() if p.poll() is None)

    def stop(self) -> None:
        with self._lock:
            for n in list(self._procs):
                p = self._procs.pop(n)
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        p.kill()
