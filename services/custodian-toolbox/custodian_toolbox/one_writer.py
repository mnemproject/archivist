"""The archive's ONE-WRITER lock across processes, on one machine (seat-expiry design §4, build row X3).

arann runs the custodian toolbox and the request processor as two processes on the same machine. Inside the
toolbox, writes already run one at a time (`arann.toolbox.Toolbox._one`), but a thread lock cannot reach the
processor. This is the same lock as a file: an exclusive `flock` on one path that both take, so a `set_seat_term`
the custodian runs in the toolbox and the processor's seat-terms lane (`expire_seat`) never interleave.

    with one_writer(path, wait=0):      # the lane: take it now or wait for the next cycle (raises WriterBusy)
    with one_writer(path, wait=600):    # the toolbox: wait for the lane's short hold

The kernel lets go of a flock when its process dies, so there is no stale lock to clear. Stdlib only."""
from __future__ import annotations

import contextlib
import os
import time
from typing import Iterator, Optional

#: the environment variable naming the lock file (arann's local.yaml sets it for the toolbox and the processor)
ENV = "MNEM_ONE_WRITER_LOCK"


class WriterBusy(RuntimeError):
    """Another process holds the one-writer lock and it was not let go of within the wait."""


@contextlib.contextmanager
def one_writer(path: str, *, wait: float = 0.0, poll: float = 0.1) -> Iterator[str]:
    """Hold the exclusive lock on `path` for the block. `wait` seconds at most (0: try once). Raises `WriterBusy`
    when it is held elsewhere for longer, and `ValueError` when no path is given (a caller that MUST hold it never
    runs without it)."""
    import fcntl  # noqa: PLC0415 — POSIX only; arann runs on macOS and Linux

    if not path or not str(path).strip():
        raise ValueError(f"no one-writer lock is configured ({ENV})")
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        end = time.monotonic() + max(0.0, float(wait))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise WriterBusy("another writer of this archive holds the one-writer lock") from None
                time.sleep(poll)
        try:
            yield str(path)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def configured(env: Optional[dict] = None) -> Optional[str]:
    """The lock path from `env` (default: this process's environment), or None when unset."""
    raw = (env if env is not None else os.environ).get(ENV)
    return str(raw).strip() if raw and str(raw).strip() else None


__all__ = ["one_writer", "configured", "WriterBusy", "ENV"]
