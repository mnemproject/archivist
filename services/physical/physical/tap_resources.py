"""Keep a tap a good neighbour on the machine it runs on (a laptop, often with other work going).

- `lower_priority()`: the tap runs at background priority (nice +10; macOS `taskpolicy -b`, Linux
  `ionice -c2 -n7`, best-effort lowest — not idle, which can starve a tap or stall a shared journal), so CPU
  and disk go to the person's own work first. On macOS `taskpolicy -b` also marks the tap's network reads
  background, and it lasts for the rest of the process.
- `MemoryGuard`: called before each source read; while the machine is short of memory it waits
  instead of reading more, so a tap never pushes a small machine into swap. It only ever sleeps — it
  never fails the tap — and it reports a pause once through `on_pause`.

The engine bounds its own read-ahead (`tap_engine.MIRROR_BYTES_BUDGET`); this guards the machine.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from typing import Callable, Optional


def _darwin_level() -> Optional[float]:
    """`kern.memorystatus_level` through sysctlbyname — no process to start, so it still answers when memory
    is tightest."""
    import ctypes
    import ctypes.util
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    val, size = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    if libc.sysctlbyname(b"kern.memorystatus_level", ctypes.byref(val), ctypes.byref(size), None, 0) != 0:
        return None
    return max(0.0, min(1.0, val.value / 100.0))


def free_memory_fraction() -> Optional[float]:
    """Fraction of memory available, 0..1, or None when unknown. macOS: `kern.memorystatus_level` (the
    kernel's own "% available"); Linux: MemAvailable / MemTotal (blind to a cgroup limit)."""
    try:
        if sys.platform == "darwin":
            try:
                lvl = _darwin_level()
                if lvl is not None:
                    return lvl
            except Exception:  # noqa: BLE001 — fall back to the command
                pass
            out = subprocess.run(["sysctl", "-n", "kern.memorystatus_level"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            return max(0.0, min(1.0, int(out) / 100.0)) if out else None
        if sys.platform.startswith("linux"):
            info = {}
            with open("/proc/meminfo", encoding="ascii") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    info[k] = int(v.split()[0])
            return info["MemAvailable"] / info["MemTotal"]
    except Exception:  # noqa: BLE001 — unknown is fine; the guard then never waits
        return None
    return None


def lower_priority(pid: Optional[int] = None) -> list[str]:
    """Best effort: nice +10 and background I/O. Returns what was applied (for the log)."""
    pid = pid or os.getpid()
    done = []
    try:
        if pid == os.getpid():
            os.nice(10)
            done.append("nice +10")
    except OSError:
        pass
    try:
        if sys.platform == "darwin" and shutil.which("taskpolicy"):
            if subprocess.run(["taskpolicy", "-b", "-p", str(pid)], capture_output=True, timeout=5).returncode == 0:
                done.append("taskpolicy -b (background CPU + I/O)")
        elif sys.platform.startswith("linux") and shutil.which("ionice"):
            if subprocess.run(["ionice", "-c2", "-n7", "-p", str(pid)], capture_output=True, timeout=5).returncode == 0:
                done.append("ionice best-effort lowest")
    except Exception:  # noqa: BLE001
        pass
    return done


class MemoryGuard:
    """`low()` — a quick, non-blocking "is memory short?" (probed at most every `every` seconds), which the engine
    uses to stop reading ahead and drain what it holds. `guard()` — called with nothing held: returns at once
    while memory is fine; otherwise sleeps in `step`-second steps until at least `min_free` is available. While
    paused, an unknown reading counts as still low (the probe fails exactly when memory is tightest) — after
    `unknown_limit` unknowns in a row it resumes, so a machine with no probe never waits forever. The pause is
    re-reported every `relog` seconds with how long it has lasted."""

    def __init__(self, min_free: float = 0.12, *, every: float = 2.0, step: float = 5.0,
                 on_pause: Optional[Callable[[str], None]] = None,
                 probe: Callable[[], Optional[float]] = free_memory_fraction,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 relog: float = 60.0, unknown_limit: int = 3):
        self.min_free, self.every, self.step = min_free, every, step
        self.on_pause, self.probe, self.sleep, self.clock = on_pause, probe, sleep, clock
        self.relog, self.unknown_limit = relog, unknown_limit
        self._next = 0.0
        self._low = False
        self._free: Optional[float] = None
        self.paused_s = 0.0
        #: called once before each pause (the tap sets its checkpoint here)
        self.before_wait: Optional[Callable[[], None]] = None

    def _say(self, msg: str) -> None:
        if self.on_pause:
            try:
                self.on_pause(msg)
            except Exception:  # noqa: BLE001 — a report never changes whether the tap waits
                pass

    def _probe(self) -> Optional[float]:
        try:
            return self.probe()
        except Exception:  # noqa: BLE001
            return None

    def low(self) -> bool:
        now = self.clock()
        if now >= self._next:
            self._next = now + self.every
            self._free = self._probe()
            self._low = self._free is not None and self._free < self.min_free
        return self._low

    def __call__(self) -> None:
        if not self.low():
            return
        free = self._free                                # the reading low() just took
        self._say(f"paused: memory low ({free:.0%} free); waiting for {self.min_free:.0%}")
        hook = getattr(self, "before_wait", None)
        if hook is not None:
            self._say("checkpointing before the pause")
            try:
                hook()                                   # e.g. the tap's checkpoint: durable before a long pause
            except OSError as e:
                # a disk pulled or a flush failing mid-pause: the next checkpoint re-checks the same blobs
                self._say(f"checkpoint before the pause failed ({type(e).__name__}: {e}); the next checkpoint "
                          "re-checks the same blobs")
            # anything else (a TapError: a blob that did not read back intact) STOPS the tap — a volume that
            # just failed fixity is never written on
        waited, unknown, said = 0.0, 0, 0.0
        while True:
            self.sleep(self.step)
            waited += self.step
            self.paused_s += self.step
            free = self._probe()
            if free is None:
                unknown += 1
                if unknown >= self.unknown_limit:
                    break
                continue
            unknown = 0
            if free >= self.min_free:
                break
            if waited - said >= self.relog:
                said = waited
                self._say(f"still paused: memory low ({free:.0%} free) for {int(waited)} s")
        self._low = False
        self._next = self.clock() + self.every
        self._say(f"resumed: {free:.0%} free" if free is not None else "resumed (memory reading unavailable)")
