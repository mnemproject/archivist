"""`python -m arann.ticker <url> <seconds>`: the request processor's heartbeat on a local archive.

The watcher wakes the processor (POST /tick) when the request book's root changes. The processor acts only on
FINALIZED requests, so one filed in a block that is not final at that wake is deferred, and on a hosted archive a
timer runs the next cycle. A local archive had no timer, so a deferred request was never routed to the custodian
(found by the A12 end-to-end run, 2026-12-05). This is that timer: one POST every few seconds, nothing else. A
failed POST (the processor restarting) is logged and tried again on the next beat."""
from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from typing import Callable

DEFAULT_SECONDS = 30.0


def beat(url: str, *, opener: Callable = urllib.request.urlopen, timeout: float = 60.0) -> str:
    """One POST to the processor's tick; returns a short line for the log."""
    req = urllib.request.Request(url, data=b"", method="POST")
    try:
        with opener(req, timeout=timeout) as r:
            return f"tick {getattr(r, 'status', '?')}"
    except urllib.error.HTTPError as e:
        return f"tick answered {e.code}"
    except (urllib.error.URLError, OSError) as e:
        return f"tick failed: {getattr(e, 'reason', e)}"


def run(url: str, every: float, *, opener: Callable = urllib.request.urlopen, sleep: Callable = time.sleep,
        beats: int = 0, log: Callable[[str], None] = print) -> None:
    """Beat every `every` seconds; `beats` > 0 stops after that many (tests)."""
    n = 0
    last = ""
    while True:
        line = beat(url, opener=opener)
        if line != last:                      # say it when it changes, not every 30 s
            log(f"[ticker] {line}")
            last = line
        n += 1
        if beats and n >= beats:
            return
        sleep(every)


def main(argv: list[str]) -> int:
    if not argv or len(argv) > 2:
        print("usage: python -m arann.ticker <processor tick url> [seconds]", file=sys.stderr)
        return 2
    every = float(argv[1]) if len(argv) == 2 else DEFAULT_SECONDS
    if every < 1:
        print("the interval must be at least 1 second", file=sys.stderr)
        return 2
    run(argv[0], every, log=lambda s: print(s, flush=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
