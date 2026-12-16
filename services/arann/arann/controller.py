"""The controller: make the machine match the manifest.

`up` starts what is declared and missing, in dependency order, and waits for each health probe before
starting what depends on it. `status` compares declared with running. `down` stops in reverse order.
Running `up` twice is safe: a service that is already running and healthy is left alone.

Every service gets a SCRUBBED environment: a short allow-list from the caller's environment (PATH, HOME,
locale, JAVA_HOME, TMPDIR), then the manifest's exports, then the service's own env. The resident backends
start the service through `env -i` with exactly that set, so a key or token in the person's shell — or in
their launchd/systemd manager's environment — never reaches a background service by accident.
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional

from . import signer
from .backends import Backend, BackendError, label_for
from .health import Probe, probe, wait_healthy
from .manifest import Manifest, Service

PASS_THROUGH = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "JAVA_HOME")
DEFAULT_TIMEOUT = 90.0
START_GRACE = 10.0
#: A worker with no port is up once its current process has lived this long. Three times the 5 s restart
#: interval of launchd (ThrottleInterval) and systemd (RestartSec), so a worker that dies a few seconds
#: after each start cannot be caught alive at the deadline.
PROCESS_SETTLE = 15.0
# a `restart_unhealthy` unit (a gcloud tunnel or proxy) is restarted by keep's tick only when it keeps failing
# its probe over this window: one missed probe (a laptop just woke, a busy node) never kills a live tunnel
REPROBE_WINDOW = 20.0
REPROBE_INTERVAL = 5.0
Say = Callable[[str], None]


class UpError(RuntimeError):
    pass


@dataclass
class UpResult:
    """What `up` did: services started, and services left waiting with the reason for each."""
    started: list[str] = field(default_factory=list)
    waiting: dict[str, str] = field(default_factory=dict)


def _launch_ready(manifest: Manifest, svc: Service, base_env: Mapping[str, str]) -> Optional[str]:
    from .launch import not_ready
    return not_ready(manifest, svc, base_env)


def settled(backend: Backend, label: str) -> bool:
    """A worker with no port is up when ITS CURRENT PROCESS has run for the settle time. A crash-looping
    one is restarted every few seconds and never gets there, however often it is seen "running"."""
    up_for = backend.uptime(label)
    return up_for is not None and up_for >= PROCESS_SETTLE


def _healthy(svc: Service, backend: Backend, label: str, check: Probe) -> bool:
    if svc.health and svc.health.process:
        return settled(backend, label)
    return check(svc.health)


@dataclass(frozen=True)
class Row:
    name: str
    where: str
    running: bool
    healthy: bool
    off: bool = False         # an optional service the person has not switched on (the network door)

    @property
    def ok(self) -> bool:
        return self.off or (self.running and self.healthy)

    @property
    def state(self) -> str:
        if self.off:
            return "off"
        return "up" if (self.running and self.healthy) else ("starting/unhealthy" if self.running else "down")


def service_env(manifest: Manifest, svc: Service, base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    base = os.environ if base is None else base
    env = {k: base[k] for k in PASS_THROUGH if k in base}
    env.update(manifest.exports)
    env.update(svc.env)
    return env


def launcher_argv(manifest: Manifest, svc: Service) -> list[str]:
    """What a unit runs: `arann launch <dep> <service> --home <ARANN_HOME>`. The launcher builds the env
    and exec()s the service, so no env value (and no secret) is ever in a unit file or an argv."""
    import sys
    arann_bin = Path(sys.executable).with_name("arann")
    if not arann_bin.exists():
        raise UpError(f"the arann command is not next to this Python ({arann_bin}); every service unit runs "
                      f"it, so reinstall arann (ops/setup.sh) before starting services")
    home = manifest.data.parent.parent           # <ARANN_HOME>/<deployment>/arann
    return [str(arann_bin), "launch", manifest.deployment, svc.name, "--home", str(home)]


def unit_env(base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """The only env a unit itself carries: the non-secret basics the launcher passes on."""
    base = os.environ if base is None else base
    return {k: base[k] for k in PASS_THROUGH if k in base}


def log_path(manifest: Manifest, svc: Service) -> Path:
    return manifest.logs / f"{svc.name}.log"


START_MARK = "--- arann: starting this unit ---"


def mark_start(log: Path) -> None:
    """A line in the (appended) log where this start begins, so a hint reads only this run's lines."""
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as f:
            f.write(f"\n{START_MARK}\n")
    except OSError:
        pass


def since_start(log: Path, lines: int = 60) -> str:
    """The log's last lines written since the most recent start mark (all of them if there is no mark)."""
    text = tail(log, lines)
    return text.rsplit(START_MARK, 1)[-1]


def tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log yet)"


def prepare(manifest: Manifest, say: Say = print) -> None:
    manifest.data.mkdir(parents=True, exist_ok=True)
    manifest.logs.mkdir(parents=True, exist_ok=True)
    if manifest.local_signer and signer.ensure(manifest.local_signer, project=manifest.project):
        say(f"  made the local URL signer ({manifest.local_signer.name}, owner-only)")


def up(manifest: Manifest, backend: Backend, *, check: Probe = probe, say: Say = print,
       timeout: float = DEFAULT_TIMEOUT, base_env: Optional[Mapping[str, str]] = None,
       run_init=subprocess.run, ready=_launch_ready, leave_running: bool = False) -> UpResult:
    """Start what the manifest declares, in order. `leave_running` (keep-healthy's tick, F5b): a unit that is
    already running is never restarted or stopped, healthy or not; one that fails its probe is only
    reported. A tick then starts what is MISSING and nothing else, so a slow probe after a laptop wakes up
    never kills a live service. The one exception is a unit marked `restart_unhealthy` (a gcloud tunnel or
    proxy, which can run with its far end gone): it holds no state, so the tick restarts it, but only after it
    has failed its probe for the whole REPROBE_WINDOW, and a failed restart never stops it or ends the tick."""
    prepare(manifest, say)
    result = UpResult()
    base = os.environ if base_env is None else base_env
    stop_elsewhere(manifest, backend, say)
    for svc in manifest.local_services():
        label = label_for(manifest.deployment, svc.name)
        missing = [rq for rq in svc.requires if not Path(rq.path).exists()]
        if svc.optional and missing:
            # switched off by the person (the network door): off, not waiting, and stopped if a unit is left
            if backend.is_running(label):
                backend.stop(label)
            say(f"  {svc.name}: off — {missing[0].hint}")
            continue
        blocked = [d for d in svc.depends_on if d in result.waiting]
        why = missing[0].hint if missing else (f"needs {', '.join(blocked)}" if blocked else None)
        if why is None and svc.image is None:
            # what `arann launch` would refuse (a founding value or secret not there yet) is a wait, not a
            # start: a unit started now would only crash-loop under KeepAlive
            why = ready(manifest, svc, base)
        if why:
            result.waiting[svc.name] = why
            if backend.is_running(label):
                # a unit from an earlier run that cannot launch now (its founding was reset, its key is
                # gone): left alone it serves stale state or crash-loops, so it stops until it can launch
                backend.stop(label)
                say(f"  {svc.name}: stopped — it can no longer launch: {why}")
            else:
                say(f"  {svc.name}: waiting — {why}")
            continue
        if svc.image:
            raise UpError(f"{svc.name} declares an image; the process controller runs processes. "
                          f"Use the compose renderer for images (A4).")
        running = backend.is_running(label)
        restarting = False
        if (leave_running and running and svc.restart_unhealthy and not check(svc.health)
                and not wait_healthy(svc.health, timeout=REPROBE_WINDOW, interval=REPROBE_INTERVAL, check=check)):
            # a tunnel or proxy that runs but has kept failing its probe for the whole window: it holds no
            # state, so keep's tick restarts it (every other running unit is left alone, F5b)
            say(f"  {svc.name}: running but not answering its health check — restarting it")
            backend.stop(label)
            running, restarting = False, True
        if leave_running and running:
            healthy_now = settled(backend, label) if (svc.health and svc.health.process) else check(svc.health)
            say(f"  {svc.name}: running" + ("" if healthy_now else " but not answering its health check — "
                                                                  "left alone; see its log"))
            continue
        is_worker = bool(svc.health and svc.health.process)
        if running and is_worker:
            # already started (by an earlier up, or KeepAlive): give THAT process the settle time rather
            # than restarting it; one that keeps dying never settles and is reported as failing
            if wait_healthy(svc.health, timeout=PROCESS_SETTLE * 3, check=lambda h: settled(backend, label)):
                say(f"  {svc.name}: already up")
                continue
            log = log_path(manifest, svc)
            raise UpError(f"{svc.name} is running but keeps restarting. Fix what its log says, then run "
                          f"`arann down {manifest.deployment}` and `arann up {manifest.deployment}`. "
                          f"Last log lines ({log}):\n{tail(log)}")
        healthy = False if is_worker else check(svc.health)
        if running and healthy:
            say(f"  {svc.name}: already up")
            continue
        if running and svc.restart_unhealthy:
            say(f"  {svc.name}: running but not answering its health check — restarting it")
            backend.stop(label)
            running, restarting = False, True
        if healthy and not running and not restarting:
            raise UpError(f"{svc.name}: something not started by arann already answers its health probe "
                          f"(ports {', '.join(map(str, svc.ports)) or '-'}). Stop whatever that is first; the "
                          f"other services and the founding records expect these ports.")
        env = service_env(manifest, svc, base_env)
        if svc.init and not Path(svc.init.creates).exists():
            say(f"  {svc.name}: first-time setup")
            Path(svc.init.creates).parent.parent.mkdir(parents=True, exist_ok=True)
            try:
                r = run_init(list(svc.init.run), env=env, capture_output=True, text=True, timeout=300)
            except (OSError, subprocess.TimeoutExpired) as e:
                raise UpError(f"{svc.name}: setup could not run: {e}") from None
            if r.returncode != 0 or not Path(svc.init.creates).exists():
                raise UpError(f"{svc.name}: setup failed (exit {r.returncode}):\n{(r.stdout or '')[-2000:]}"
                              f"{(r.stderr or '')[-2000:]}")
        log = log_path(manifest, svc)
        if svc.restart_unhealthy:
            mark_start(log)
        say(f"  {svc.name}: starting")
        try:
            backend.start(label, launcher_argv(manifest, svc), unit_env(base_env), log)
        except (BackendError, OSError, ValueError) as e:
            raise UpError(f"{svc.name}: could not start: {e}") from None
        # launchd/systemd report a just-bootstrapped job as "not running" for a moment, and KeepAlive
        # restarts a crashing one; so a dead process only ends the wait once the grace period is over.
        began = time.monotonic()
        alive = lambda: backend.is_running(label) or time.monotonic() - began < START_GRACE  # noqa: E731
        probe_fn = check
        if svc.health and svc.health.process:     # no port: up = the same process running for the settle time
            probe_fn = lambda h: settled(backend, label)  # noqa: E731
        if not wait_healthy(svc.health, timeout=timeout, check=probe_fn, alive=alive):
            exited = not backend.is_running(label)
            why = "exited" if exited else f"did not become healthy within {timeout:.0f}s"
            hint = None
            if svc.restart_unhealthy:
                from .gcpplace import signin_hint
                hint = signin_hint(since_start(log))
                if not exited and not hint:
                    # the tunnel runs and its sign-in is fine: the far end is slow (a VM still booting, a node
                    # in its first sync). Leave it running, as the old port-only probe did, and go on
                    say(f"  {svc.name}: running, but what it reaches did not answer yet — left running; "
                        f"`arann status {manifest.deployment}` shows when it does")
                    result.started.append(svc.name)
                    continue
                if leave_running:
                    # keep's tick never ends early for it: the other units still get their look
                    if hint:     # restarting cannot help until the person signs in again: stop, say so
                        backend.stop(label)
                        say(f"  {svc.name}: {hint}")
                    else:
                        say(f"  {svc.name}: restarted but {why}; the next tick looks again")
                    continue
            backend.stop(label)
            last = tail(log)
            raise UpError(f"{svc.name} {why}" + (f": {hint}" if hint else "") +
                          f". Last log lines ({log}):\n{last}")
        say(f"  {svc.name}: up")
        result.started.append(svc.name)
    return result


def status(manifest: Manifest, backend: Backend, *, check: Probe = probe) -> list[Row]:
    rows = []
    for s in manifest.ordered():
        if s.where != "local":
            continue
        label = label_for(manifest.deployment, s.name)
        running = backend.is_running(label)
        healthy = _healthy(s, backend, label, check) if running else (
            False if s.health and s.health.process else check(s.health))
        off = s.optional and not running and any(not Path(rq.path).exists() for rq in s.requires)
        rows.append(Row(name=s.name, where=s.where, running=running, healthy=healthy, off=off))
    return rows


def loaded(manifest: Manifest, backend: Backend) -> list[str]:
    """The local services whose unit is live in any way: running, or loaded but not running (crash-looping,
    in a restart throttle, activating). A database is at rest only when this is empty."""
    is_loaded = getattr(backend, "is_loaded", None)
    out = []
    for s in manifest.ordered():
        if s.where != "local":
            continue
        label = label_for(manifest.deployment, s.name)
        if backend.is_running(label) or (is_loaded is not None and is_loaded(label)):
            out.append(s.name)
    return out


class DownResult(list):
    """The services `down` stopped (a list, as before), plus `failed`: those it could not stop."""

    def __init__(self, stopped=(), failed=()):
        super().__init__(stopped)
        self.failed = list(failed)


def stop_elsewhere(manifest: Manifest, backend: Backend, say: Say = print) -> list[str]:
    """Stop this machine's units of the parts that run elsewhere now (moved to GCP): left running they hold
    ports the tunnel and the proxy need, and KeepAlive would restart them forever."""
    stopped = []
    for svc in getattr(manifest, "services", ()):
        if svc.where == "local":
            continue
        label = label_for(manifest.deployment, svc.name)
        try:
            if backend.is_running(label):
                backend.stop(label)
                stopped.append(svc.name)
                say(f"  {svc.name}: stopped here — it runs on {svc.where.upper()} now")
        except (BackendError, OSError) as e:
            say(f"  {svc.name}: could not stop its old unit here: {e}")
    return stopped


def down(manifest: Manifest, backend: Backend, *, say: Say = print) -> DownResult:
    result = DownResult()
    for name in stop_elsewhere(manifest, backend, say):
        result.append(name)
    for svc in reversed(manifest.local_services()):
        label = label_for(manifest.deployment, svc.name)
        if backend.is_running(label):
            say(f"  {svc.name}: stopping")
            result.append(svc.name)
        try:
            backend.stop(label)
        except (BackendError, OSError) as e:    # keep going: one stuck unit must not strand the rest
            say(f"  {svc.name}: could not stop cleanly: {e}")
            result.failed.append(svc.name)
    return result
