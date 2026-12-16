"""Process backends: how a declared service is made to run on this machine.

- `LaunchdBackend` (macOS) and `SystemdBackend` (Linux): RESIDENT. Each service becomes a per-user unit
  with KeepAlive / Restart=always, so it comes back after a crash or a reboot. This is the default, the
  same mechanism `ops/arann-install.sh` already uses for the processor and listener.
- `SessionBackend`: plain child processes detached from the terminal, tracked by an identity file (pid,
  process start time, program). No unit is installed, nothing survives a reboot. Used by tests and by
  `arann up --session`.

Every backend gets the same inputs: a label, an argv, an env, and the log path. Resident units run the
service through `/usr/bin/env -i NAME=value … argv`, so the service sees exactly the env it was given and
nothing the user's launchd or systemd manager happens to carry (`launchctl setenv`,
`systemctl --user import-environment`). The unit text is rendered by pure functions, so it can be tested
without touching launchctl or systemctl.
"""
from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence
from xml.sax.saxutils import escape

ENV_BIN = "/usr/bin/env"


class BackendError(RuntimeError):
    """A backend could not start or stop a unit; the message says what launchctl/systemctl/the OS said."""


class Backend(Protocol):
    name: str

    def start(self, label: str, argv: Sequence[str], env: Mapping[str, str], log: Path) -> None: ...
    def stop(self, label: str) -> None: ...
    def is_running(self, label: str) -> bool: ...
    def uptime(self, label: str) -> float | None: ...


def label_for(deployment: str, service: str) -> str:
    # `.svc.` keeps arann's units apart from ops/arann-install.sh's com.mnem.arann.<dep>.processor/.listener
    return f"com.mnem.arann.{deployment}.svc.{service}"


def clean_argv(argv: Sequence[str], env: Mapping[str, str]) -> list[str]:
    """`env -i K=V … argv`: the service starts with exactly `env`, nothing inherited."""
    return [ENV_BIN, "-i", *(f"{k}={v}" for k, v in sorted(env.items())), *argv]


# ---- rendering (pure) ------------------------------------------------------------------------------

def render_plist(label: str, argv: Sequence[str], env: Mapping[str, str], log: Path) -> str:
    args = "".join(f"\n    <string>{escape(a)}</string>" for a in clean_argv(argv, env))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{escape(label)}</string>
  <key>ProgramArguments</key><array>{args}
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>{escape(str(log))}</string>
  <key>StandardErrorPath</key><string>{escape(str(log))}</string>
</dict></plist>
"""


def _sd_exec_word(arg: str) -> str:
    # ExecStart= words: double-quoted; escape backslash and quote; %% for specifiers, $$ for variables.
    if "\n" in arg or "\r" in arg:
        raise ValueError("a newline cannot appear in a unit's command")
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def render_unit(label: str, argv: Sequence[str], env: Mapping[str, str], log: Path) -> str:
    logp = str(log).replace("%", "%%")
    if "\n" in logp:
        raise ValueError("a newline cannot appear in the log path")
    return f"""[Unit]
Description=arann {label}

[Service]
ExecStart={' '.join(_sd_exec_word(a) for a in clean_argv(argv, env))}
Restart=always
RestartSec=5
StandardOutput=append:{logp}
StandardError=append:{logp}

[Install]
WantedBy=default.target
"""


# ---- uptime ----------------------------------------------------------------------------------------
#
# "Running" is not "up": launchd and systemd restart a crashing service every 5 s, so a worker that dies a
# second after each start is "running" whenever it is looked at just after a restart. Health for a worker
# without a port is therefore "THIS process has been running for the settle time", read from the main pid.

def parse_etime(text: str) -> float | None:
    """`ps -o etime=`: `[[dd-]hh:]mm:ss` → seconds."""
    text = text.strip()
    if not text:
        return None
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
    parts = [int(x) for x in text.split(":")]
    if not 2 <= len(parts) <= 3:
        return None
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts
    return float(((days * 24 + h) * 60 + m) * 60 + sec)


def pid_uptime(pid: int) -> float | None:
    try:
        r = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        return parse_etime(r.stdout)
    except ValueError:
        return None


def launchd_pid(print_output: str) -> int | None:
    """The job's own `pid = N` line from `launchctl print` (the first one: nested sections come later)."""
    for line in print_output.splitlines():
        stripped = line.strip()
        if stripped.startswith("pid = "):
            try:
                return int(stripped.split("=", 1)[1])
            except ValueError:
                return None
    return None


# ---- resident backends -----------------------------------------------------------------------------

def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True)


class LaunchdBackend:
    name = "launchd"

    def __init__(self, agents_dir: Path | None = None, run=_run, sleep: Callable[[float], None] = time.sleep,
                 gone_timeout: float = 30.0):
        self.agents = agents_dir or Path.home() / "Library" / "LaunchAgents"
        self.domain = f"gui/{os.getuid()}"
        self._run = run
        self._sleep = sleep
        self._gone_timeout = gone_timeout

    def _plist(self, label: str) -> Path:
        return self.agents / f"{label}.plist"

    def _loaded(self, label: str) -> bool:
        return self._run(["launchctl", "print", f"{self.domain}/{label}"]).returncode == 0

    def _bootout_and_wait(self, label: str) -> None:
        """`bootout` is ASYNC (gh#129): the old job may still be tearing down — for the datastore, a bash
        wrapper waiting on its java child — when bootout returns. Wait until launchd forgets the label."""
        self._run(["launchctl", "bootout", f"{self.domain}/{label}"])
        waited = 0.0
        while self._loaded(label) and waited < self._gone_timeout:
            self._sleep(0.25)
            waited += 0.25

    def start(self, label, argv, env, log):
        self.agents.mkdir(parents=True, exist_ok=True)
        log.parent.mkdir(parents=True, exist_ok=True)
        self._bootout_and_wait(label)
        self._plist(label).write_text(render_plist(label, argv, env, log))
        r = self._run(["launchctl", "bootstrap", self.domain, str(self._plist(label))])
        if r.returncode != 0:
            self._bootout_and_wait(label)       # one retry after a full teardown
            r = self._run(["launchctl", "bootstrap", self.domain, str(self._plist(label))])
        if r.returncode != 0:
            raise BackendError(f"launchctl bootstrap {label} failed: {r.stderr.strip() or r.returncode}")

    def stop(self, label):
        self._bootout_and_wait(label)
        self._plist(label).unlink(missing_ok=True)

    def is_running(self, label):
        r = self._run(["launchctl", "print", f"{self.domain}/{label}"])
        return r.returncode == 0 and "state = running" in r.stdout

    def is_loaded(self, label):
        """Loaded in launchd at all: a job between crashes or in its restart throttle is "not running" but
        KeepAlive starts it again, so for "is it at rest" it counts."""
        return self._loaded(label)

    def uptime(self, label, *, pid_uptime=pid_uptime):
        r = self._run(["launchctl", "print", f"{self.domain}/{label}"])
        if r.returncode != 0 or "state = running" not in r.stdout:
            return None
        pid = launchd_pid(r.stdout)
        return pid_uptime(pid) if pid else None


class SystemdBackend:
    name = "systemd"

    def __init__(self, units_dir: Path | None = None, run=_run):
        self.units = units_dir or Path.home() / ".config" / "systemd" / "user"
        self._run = run

    def start(self, label, argv, env, log):
        self.units.mkdir(parents=True, exist_ok=True)
        log.parent.mkdir(parents=True, exist_ok=True)
        (self.units / f"{label}.service").write_text(render_unit(label, argv, env, log))
        self._run(["systemctl", "--user", "daemon-reload"])
        self._run(["systemctl", "--user", "reset-failed", f"{label}.service"])
        self._run(["systemctl", "--user", "enable", f"{label}.service"])
        # restart, not `enable --now`: an active-but-unhealthy unit must actually be restarted
        r = self._run(["systemctl", "--user", "restart", f"{label}.service"])
        if r.returncode != 0:
            raise BackendError(f"systemctl restart {label} failed: {r.stderr.strip() or r.returncode}")

    def stop(self, label):
        self._run(["systemctl", "--user", "disable", "--now", f"{label}.service"])
        (self.units / f"{label}.service").unlink(missing_ok=True)
        self._run(["systemctl", "--user", "daemon-reload"])

    def is_running(self, label):
        return self._run(["systemctl", "--user", "is-active", "--quiet", f"{label}.service"]).returncode == 0

    def is_loaded(self, label):
        """A unit arann installed and has not stopped (its file is still there: Restart= brings it back), or
        one systemd is activating (`activating (auto-restart)`), deactivating or reloading."""
        if (self.units / f"{label}.service").exists():
            return True
        r = self._run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", f"{label}.service"])
        return r.returncode == 0 and r.stdout.strip() in ("active", "activating", "deactivating", "reloading")

    def uptime(self, label, *, pid_uptime=pid_uptime):
        if not self.is_running(label):
            return None
        r = self._run(["systemctl", "--user", "show", "-p", "MainPID", "--value", f"{label}.service"])
        try:
            pid = int(r.stdout.strip())
        except ValueError:
            return None
        return pid_uptime(pid) if pid > 0 else None


# ---- session backend -------------------------------------------------------------------------------

def _start_time(pid: int) -> str | None:
    """The process's start time as `ps` prints it — with the pid, an identity a reused pid cannot fake."""
    try:
        r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout.strip()
    return out if r.returncode == 0 and out else None


class SessionBackend:
    """Detached child processes. Each start records {pid, start time, program} under `run_dir`; a process
    is ours only while all three still match, so a pid reused after a reboot is never signalled."""
    name = "session"

    def __init__(self, run_dir: Path, start_time: Callable[[int], str | None] = _start_time):
        self.run_dir = run_dir
        self._start_time = start_time

    def _idfile(self, label: str) -> Path:
        return self.run_dir / f"{label}.json"

    def _ours(self, label: str) -> int | None:
        """The recorded pid, if that exact process is still alive and is the group leader we started."""
        try:
            ident = json.loads(self._idfile(label).read_text())
            pid = int(ident["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not _alive(pid):
            return None
        if self._start_time(pid) != ident.get("start"):
            return None
        try:
            if os.getpgid(pid) != pid:
                return None
        except (ProcessLookupError, PermissionError):
            return None
        return pid

    def start(self, label, argv, env, log):
        self.stop(label)              # never leave an earlier copy orphaned on the port
        self.run_dir.mkdir(parents=True, exist_ok=True)
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as out:
            try:
                p = subprocess.Popen(list(argv), env=dict(env), stdout=out, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                raise BackendError(f"could not start {argv[0]}: {e}") from None
        ident = {"pid": p.pid, "start": self._start_time(p.pid), "program": argv[0]}
        self._idfile(label).write_text(json.dumps(ident) + "\n")

    def stop(self, label, *, grace: float = 25.0):
        pid = self._ours(label)
        if pid:
            try:
                os.killpg(pid, signal.SIGTERM)       # the whole group: the emulator scripts start a java child
                deadline = time.monotonic() + grace
                while _alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.1)
                if _alive(pid):
                    os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self._idfile(label).unlink(missing_ok=True)

    def is_running(self, label):
        return self._ours(label) is not None

    def is_loaded(self, label):
        return self.is_running(label)         # nothing restarts a session process

    def uptime(self, label, *, pid_uptime=pid_uptime):
        pid = self._ours(label)
        return pid_uptime(pid) if pid else None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False          # someone else's process: never ours
    try:                      # a zombie child of this process counts as dead
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def resident_backend() -> Backend:
    system = platform.system()
    if system == "Darwin":
        return LaunchdBackend()
    if system == "Linux":
        return SystemdBackend()
    raise BackendError(f"no resident backend for {system}; use --session")
