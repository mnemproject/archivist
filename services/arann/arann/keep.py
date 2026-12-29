"""`arann keep`: keep a resident deployment healthy on a timer (docs/chain-console-plan.md, F5b).

Resident units already come back when their process EXITS (launchd `KeepAlive`, systemd `Restart=always`).
What they do not do is notice a unit that was booted out or failed to start, or a service that runs but no
longer answers its health check. `arann up` does: it is idempotent, it leaves healthy services alone, it
starts what is missing in dependency order, and it reports anything running but unhealthy. So keep-healthy
is a per-user timer that runs

    arann keep <deployment> tick

every `INTERVAL` seconds. A tick runs `arann up <deployment> --resident` (never a bare `up`) in its
leave-running mode: it starts a unit that is MISSING, and never restarts or stops one that runs, healthy or
not (an unhealthy one is only reported in the tick's log). The one exception is a gcloud tunnel or proxy
(`restart_unhealthy`): one that has failed its probe for a whole re-probe window is restarted. It runs ONLY when the deployment is meant to be up: its state file says `up: true` and it runs resident. **A deployment the person
stopped (`arann down`, the console's Stop) is left stopped**: the tick says so in its log and does nothing,
so a Stop made to copy, move or reset the chain's data is never undone behind the person's back.

Only a RESIDENT deployment can be kept. A session deployment's processes belong to the terminal that started
them, and a timer job's children are cleaned up when the job ends, so the timer would start services that
then die with it.

The timer unit is rendered by pure functions (tested without launchctl or systemctl). Like every arann unit,
it runs through `env -i` with only the non-secret basics (`controller.unit_env`) and `ARANN_HOME`; no secret
is ever in a unit file or an argv.
"""
from __future__ import annotations

import os
import platform
import sys
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence
from xml.sax.saxutils import escape

from .backends import _run, _sd_exec_word, clean_argv

INTERVAL = 300


class KeepError(RuntimeError):
    """Keep-healthy could not be turned on or off; the message says why."""


def keep_label(deployment: str) -> str:
    # not under `.svc.`: arann's service units live there, and `status` must never count the timer as one
    return f"com.mnem.arann.{deployment}.keep"


def keep_argv(arann_bin: str, deployment: str) -> list[str]:
    return [arann_bin, "keep", deployment, "tick"]


def should_tick(state: dict) -> tuple[bool, str]:
    """(run `up` now?, why). Only a deployment the person left UP, running resident."""
    backend = state.get("backend")
    if backend not in ("launchd", "systemd"):
        return False, f"it runs as {backend or 'nothing yet'}, not resident"
    if state.get("up") is not True:
        return False, "it was stopped (arann down), so it stays stopped until someone starts it"
    return True, "up and resident"


def render_keep_plist(label: str, argv: Sequence[str], env: Mapping[str, str], log: Path,
                      interval: int = INTERVAL) -> str:
    args = "".join(f"\n    <string>{escape(a)}</string>" for a in clean_argv(argv, env))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{escape(label)}</string>
  <key>ProgramArguments</key><array>{args}
  </array>
  <key>StartInterval</key><integer>{int(interval)}</integer>
  <key>RunAtLoad</key><false/>
  <key>StandardOutPath</key><string>{escape(str(log))}</string>
  <key>StandardErrorPath</key><string>{escape(str(log))}</string>
</dict></plist>
"""


def render_keep_units(label: str, argv: Sequence[str], env: Mapping[str, str], log: Path,
                      interval: int = INTERVAL, what: str = "keep-healthy",
                      calendar: Optional[str] = None) -> tuple[str, str]:
    """(the oneshot .service, the .timer that runs it)."""
    logp = str(log).replace("%", "%%")
    if "\n" in logp:
        raise ValueError("a newline cannot appear in the log path")
    service = f"""[Unit]
Description=arann {what} {label}

[Service]
Type=oneshot
ExecStart={' '.join(_sd_exec_word(a) for a in clean_argv(argv, env))}
StandardOutput=append:{logp}
StandardError=append:{logp}
"""
    # a calendar timer (not a monotonic one) keeps its place through a suspend: `Persistent` runs a tick missed
    # while the machine slept or was off as soon as it is up again
    when = (f"OnCalendar={calendar}\nPersistent=true" if calendar else
            f"OnBootSec={int(interval)}\nOnActiveSec={int(interval)}\nOnUnitActiveSec={int(interval)}")
    timer = f"""[Unit]
Description=arann {what} timer {label}

[Timer]
{when}
Unit={label}.service

[Install]
WantedBy=timers.target
"""
    return service, timer


def arann_bin() -> str:
    """The arann console script beside this Python, as every arann unit runs it (controller.launcher_argv)."""
    from . import zipinstall
    b = zipinstall.current_arann() or Path(sys.executable).with_name("arann")    # a download: whatever is current
    if not b.exists():
        raise KeepError(f"the arann command is not next to this Python ({b}); reinstall arann (ops/setup.sh)")
    return str(b)


class Keeper:
    """Turn the timer on or off, or read whether it is on. `run` is subprocess.run-shaped (tests fake it)."""

    def __init__(self, deployment: str, *, home: Path, log: Path, env: Mapping[str, str],
                 system: Optional[str] = None, run: Callable[[Sequence[str]], object] = _run,
                 agents_dir: Optional[Path] = None, units_dir: Optional[Path] = None,
                 arann: Callable[[], str] = arann_bin, sleep: Callable[[float], None] = None,
                 gone_timeout: float = 30.0):
        self.deployment, self.home, self.log = deployment, home, log
        self.env = {**env, "ARANN_HOME": str(home)}
        self.system = system or platform.system()
        self._run = run
        self.agents = agents_dir or Path.home() / "Library" / "LaunchAgents"
        self.units = units_dir or Path.home() / ".config" / "systemd" / "user"
        self._arann = arann
        import time as _time
        self._sleep = sleep or _time.sleep
        self.gone_timeout = gone_timeout
        self.label = keep_label(deployment)
        self.what = "keep-healthy"
        self.calendar: Optional[str] = None

    def _argv(self) -> list[str]:
        return keep_argv(self._arann(), self.deployment)

    def _check_backend(self, backend_name: Optional[str]) -> None:
        if backend_name not in ("launchd", "systemd"):
            raise KeepError(f"{self.deployment} is not running resident (it ran as {backend_name or 'nothing yet'}); "
                            f"start it with `arann up {self.deployment} --resident` first")

    def _plist(self) -> Path:
        return self.agents / f"{self.label}.plist"

    def _domain(self) -> str:
        return f"gui/{os.getuid()}"

    def _loaded(self) -> bool:
        return self._run(["launchctl", "print", f"{self._domain()}/{self.label}"]).returncode == 0

    def _bootout_and_wait(self) -> None:
        """`bootout` is asynchronous (backends.py, gh#129): wait until launchd forgets the label, so a
        bootstrap right after it is not refused for a job that is still tearing down."""
        self._run(["launchctl", "bootout", f"{self._domain()}/{self.label}"])
        waited = 0.0
        while self._loaded() and waited < self.gone_timeout:
            self._sleep(0.25)
            waited += 0.25

    def is_on(self) -> bool:
        if self.system == "Darwin":
            return self._loaded()           # loaded is what runs; the plist alone is not "on"
        if self.system == "Linux":
            return self._run(["systemctl", "--user", "is-enabled", "--quiet", f"{self.label}.timer"]).returncode == 0
        return False

    def on(self, backend_name: Optional[str], interval: int = INTERVAL, *, resident: bool = True) -> None:
        """Install and load the timer. Refused unless the deployment last ran resident; `resident` False for an archive on
        Google Cloud, whose tick only looks for updates."""
        if resident:
            self._check_backend(backend_name)
        argv = self._argv()
        self.log.parent.mkdir(parents=True, exist_ok=True)
        if self.system == "Darwin":
            self.agents.mkdir(parents=True, exist_ok=True)
            self._bootout_and_wait()
            self._plist().write_text(render_keep_plist(self.label, argv, self.env, self.log, interval))
            r = self._run(["launchctl", "bootstrap", self._domain(), str(self._plist())])
            if r.returncode != 0:
                self._plist().unlink(missing_ok=True)
                raise KeepError(f"launchctl bootstrap {self.label} failed: {(r.stderr or '').strip() or r.returncode}")
        elif self.system == "Linux":
            self.units.mkdir(parents=True, exist_ok=True)
            service, timer = render_keep_units(self.label, argv, self.env, self.log, interval, self.what, self.calendar)
            (self.units / f"{self.label}.service").write_text(service)
            (self.units / f"{self.label}.timer").write_text(timer)
            self._run(["systemctl", "--user", "daemon-reload"])
            r = self._run(["systemctl", "--user", "enable", "--now", f"{self.label}.timer"])
            if r.returncode != 0:
                for ext in ("timer", "service"):
                    (self.units / f"{self.label}.{ext}").unlink(missing_ok=True)
                self._run(["systemctl", "--user", "daemon-reload"])
                raise KeepError(f"systemctl enable {self.label}.timer failed: {(r.stderr or '').strip() or r.returncode}")
        else:
            raise KeepError(f"no resident timer for {self.system}")

    def off(self) -> None:
        """Unload and remove the timer, then read it back: a timer still loaded is an error, never "off"."""
        if self.system == "Darwin":
            self._bootout_and_wait()
            if self._loaded():
                raise KeepError(f"launchd still has {self.label} loaded; the plist is left in place")
            self._plist().unlink(missing_ok=True)
        elif self.system == "Linux":
            self._run(["systemctl", "--user", "disable", "--now", f"{self.label}.timer"])
            for ext in ("timer", "service"):
                (self.units / f"{self.label}.{ext}").unlink(missing_ok=True)
            self._run(["systemctl", "--user", "daemon-reload"])
            if self.is_on():
                raise KeepError(f"systemd still has {self.label}.timer enabled")
