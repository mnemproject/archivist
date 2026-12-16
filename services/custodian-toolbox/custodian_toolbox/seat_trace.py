"""seat_trace — where the seconds go in `join_accept` (SR6a of docs/design/seat-answer-resend.md).

A measurement, not a change: it records, per audit step, the seconds since the previous step and the writes the
stack made in between (anchors, index pushes, ch1 operator-seat filings), each with the book and its own seconds.
One test seat on a test deployment then names the ~21 index pushes the design could not explain by reading.

HOW IT SEES WRITES. At the two points every write passes through, not at the tools' call sites:
  * INDEX WRITES: `CountingIndexPusher` wraps the index pusher the stack's tee and `LiveStack.push_projection` both
    use (`build_live_stack` installs it), so every `put_book` / `refresh_paths` / `stamp_rows` / `remove_book`, from
    whichever caller, is one event with its book and seconds.
  * ANCHORS: `count_anchors` wraps the chain client's `update_custodian_metadata*` (the anchor extrinsic itself), so
    an anchor made through a raw Databook (the directory's pinned anchor, the identity copy, invite grants) counts
    exactly like one made through the LiveStack.
Events are recorded ONLY while a `SeatTrace` is active (the newest one), and its buffer is bounded, so a host that
keeps the LiveStack for the whole process and runs thousands of other tools accumulates nothing.

The trace never carries a key, a token or a name: step names, book uuids, channel numbers and seconds only.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable, Optional

MAX_EVENTS = 2000                      # a seat makes tens; the cap only guards a trace that is never closed
_lock = threading.Lock()
_active: Optional["SeatTrace"] = None


def emit(kind: str, book: Any, channel: Any, seconds: float, ok: bool) -> None:
    """Note one write for the active trace (a no-op when none is active)."""
    t = _active
    if t is not None:
        t._events.append({"kind": kind, "book": None if book is None else str(book), "channel": channel,
                          "seconds": round(seconds, 3), "ok": ok})


def _timed(kind: str, book: Any, channel: Any, fn: Callable[[], Any]) -> Any:
    t0 = time.monotonic()
    ok = False
    try:
        out = fn()
        ok = True
        return out
    finally:
        emit(kind, book, channel, time.monotonic() - t0, ok)


class CountingIndexPusher:
    """Delegates everything to the real pusher; counts its write verbs. Reads and attributes pass through."""

    _WRITES = ("put_book", "refresh_paths", "stamp_rows", "remove_book")

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name in self._WRITES and callable(attr):
            def counted(book_uuid: Any = None, *a: Any, **k: Any) -> Any:
                return _timed("index_" + name, book_uuid, None, lambda: attr(book_uuid, *a, **k))
            return counted
        return attr


def count_anchors(mnembook: Any) -> Any:
    """Wrap the anchor extrinsics of the chain client in place (once); returns it."""
    if getattr(mnembook, "_seat_trace_counted", False):
        return mnembook
    for name in ("update_custodian_metadata", "update_custodian_metadata_with_arikuris"):
        fn = getattr(mnembook, name, None)
        if callable(fn):
            def make(fn: Callable[..., Any]) -> Callable[..., Any]:
                def counted(channel_id: Any = None, *a: Any, **k: Any) -> Any:
                    return _timed("anchor", None, channel_id, lambda: fn(channel_id, *a, **k))
                return counted
            setattr(mnembook, name, make(fn))
    mnembook._seat_trace_counted = True
    return mnembook


class SeatTrace:
    def __init__(self, stack: Any = None, *, clock: Optional[Callable[[], float]] = None) -> None:
        global _active
        self._clock = clock or time.monotonic
        self._events: deque = deque(maxlen=MAX_EVENTS)
        self._t0 = self._last = self._clock()
        self._steps: list[dict] = []
        with _lock:
            _active = self                      # the newest trace is the active one; summary() releases it

    def _release(self) -> None:
        global _active
        with _lock:
            if _active is self:
                _active = None

    def mark(self, step: str) -> None:
        """Close the stretch that ended with `step`: its seconds, and the writes made during it."""
        now = self._clock()
        events = []
        while True:                         # pop, never iterate: another thread may be appending
            try:
                events.append(dict(self._events.popleft()))
            except IndexError:
                break
        self._steps.append({"step": step, "seconds": round(now - self._last, 3), "writes": events})
        self._last = now

    def summary(self) -> dict:
        """`{total_seconds, steps, writes: {<kind>: n}, by_book: {<book>: {<kind>: n}}}`."""
        self._release()
        kinds: dict[str, int] = {}
        books: dict[str, dict[str, int]] = {}
        for s in self._steps:
            for e in s["writes"]:
                k = str(e.get("kind", "?"))
                kinds[k] = kinds.get(k, 0) + 1
                b = str(e.get("book") or (f"channel:{e['channel']}" if e.get("channel") is not None else "?"))
                books.setdefault(b, {})
                books[b][k] = books[b].get(k, 0) + 1
        return {"total_seconds": round(self._last - self._t0, 3), "steps": list(self._steps),
                "writes": kinds, "by_book": books}


class TracedAudit(list):
    """The audit list, marking the trace on every appended step (so `_record` and the direct `audit.append(...)`
    of the directory steps are both covered)."""

    def __init__(self, trace: SeatTrace) -> None:
        super().__init__()
        self._trace = trace

    def append(self, entry: dict) -> None:  # type: ignore[override]
        super().append(entry)
        step = entry.get("step") if isinstance(entry, dict) else None
        self._trace.mark(str(step or "?"))
